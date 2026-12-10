import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Tuple

from app.constants import (
    DHAKA_TZ,
    MONEY_IN_TYPES,
    MONEY_OUT_TYPES,
    MONEY_TYPES,
)
from app.features import (
    parse_ts,
    compute_fact_or_feature,
    eval_condition,
)
from app.compiler import compile_ruleset, CompilationError


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass
class PendingEntry:
    payload_str: str
    event: dict
    future: asyncio.Future


@dataclass
class SessionState:
    session_id: str
    gap_timeout_ms: int
    hold_capacity_per_hour: int
    accounts: dict[str, dict]  # account_id -> {"customer_id": str, "balance": int, "frozen": bool}
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_expected_seq: int = 1
    active_ruleset: Optional[dict] = None
    history: list[tuple[datetime, dict]] = field(default_factory=list)
    processed: dict[int, tuple[str, int, dict]] = field(default_factory=dict)  # seq -> (canonical_payload, status, body)
    processed_events: dict[int, dict] = field(default_factory=dict)  # seq -> event
    pending: dict[int, PendingEntry] = field(default_factory=dict)
    dropped_seqs: set[int] = field(default_factory=set)
    holds_per_hour: dict[str, int] = field(default_factory=dict)  # "YYYY-MM-DDTHH" -> count
    hold_status: dict[int, str] = field(default_factory=dict)  # seq -> "OPEN" | "RESOLVED"
    confirmed_fraud_payees: set[str] = field(default_factory=set)
    active_timer_target: Optional[int] = None


class NightWatchEngine:
    def __init__(self) -> None:
        self.sessions: dict[str, SessionState] = {}
        self.global_lock = asyncio.Lock()

    async def handle_event(self, event: dict) -> Tuple[int, dict]:
        sid = event["session_id"]
        seq = event["seq"]
        etype = event["type"]
        p_str = canonical_json(event)

        if etype == "SESSION_START":
            async with self.global_lock:
                if sid in self.sessions:
                    session = self.sessions[sid]
                else:
                    cfg = event["config"]
                    accs = {
                        a["account_id"]: {
                            "customer_id": a["customer_id"],
                            "balance": a["balance"],
                            "frozen": False,
                        }
                        for a in cfg["accounts"]
                    }
                    session = SessionState(
                        session_id=sid,
                        gap_timeout_ms=cfg["gap_timeout_ms"],
                        hold_capacity_per_hour=cfg["hold_capacity_per_hour"],
                        accounts=accs,
                    )
                    self.sessions[sid] = session

            async with session.lock:
                if 1 in session.processed:
                    stored_p, status, body = session.processed[1]
                    if stored_p == p_str:
                        return status, body
                    return 409, {"error": "PAYLOAD_MISMATCH"}

                # Compile initial ruleset
                ruleset_raw = event["config"]["rules"]
                try:
                    compiled = await compile_ruleset(ruleset_raw)
                    session.active_ruleset = compiled
                    status, body = 200, {
                        "decision": "ACK",
                        "reason_codes": ["NONE"],
                        "matched_rules": [],
                        "actions": [],
                    }
                except CompilationError:
                    session.active_ruleset = {
                        "default": ruleset_raw.get("default", {"decision": "APPROVE", "reason": "NONE"}),
                        "rules": [],
                        "referenced_facts": [],
                    }
                    status, body = 422, {"error": "COMPILATION_FAILED"}

                session.processed[1] = (p_str, status, body)
                session.processed_events[1] = event
                session.history.append((parse_ts(event["ts"]), event))
                session.next_expected_seq = 2
                return status, body

        # Non-SESSION_START event
        async with self.global_lock:
            session = self.sessions.get(sid)

        if session is None:
            return 400, {"error": "UNKNOWN_SESSION"}

        # Account existence validation (stateless per night config)
        if etype in MONEY_TYPES:
            acc_id = event["account_id"]
            if acc_id not in session.accounts:
                return 400, {"error": "UNKNOWN_ACCOUNT"}
            if session.accounts[acc_id]["customer_id"] != event["customer"]["id"]:
                return 400, {"error": "UNKNOWN_ACCOUNT"}
            if etype == "TRANSFER" and event["rail"] == "INTERNAL":
                cp_acc = event["counterparty"]["account_id"]
                if cp_acc not in session.accounts:
                    return 400, {"error": "UNKNOWN_ACCOUNT"}

        loop = asyncio.get_running_loop()
        wait_future: Optional[asyncio.Future] = None

        async with session.lock:
            # 1. Idempotency check on already processed seq
            if seq in session.processed:
                stored_p, status, body = session.processed[seq]
                if stored_p == p_str:
                    return status, body
                return 409, {"error": "PAYLOAD_MISMATCH"}

            # 2. Duplicate check on currently buffered pending seq
            if seq in session.pending:
                entry = session.pending[seq]
                if entry.payload_str != p_str:
                    return 409, {"error": "PAYLOAD_MISMATCH"}
                wait_future = entry.future

            # 3. Stale seq check (night already moved past this seq)
            elif seq < session.next_expected_seq:
                return 409, {"error": "STALE_SEQ"}

            # 4. Exact next expected seq
            elif seq == session.next_expected_seq:
                status, body = await self._execute_single_event(session, event, p_str)
                await self._drain_consecutive(session)
                self._ensure_gap_timer(session)
                return status, body

            # 5. Out-of-order future seq (seq > next_expected_seq)
            else:
                fut = loop.create_future()
                session.pending[seq] = PendingEntry(payload_str=p_str, event=event, future=fut)
                self._ensure_gap_timer(session)
                wait_future = fut

        # Wait outside session.lock for gap resolution
        return await wait_future

    def _ensure_gap_timer(self, session: SessionState) -> None:
        if not session.pending:
            session.active_timer_target = None
            return
        target = session.next_expected_seq
        if session.active_timer_target == target:
            return
        session.active_timer_target = target
        asyncio.create_task(self._gap_timeout_worker(session, target))

    async def _gap_timeout_worker(self, session: SessionState, target_seq: int) -> None:
        await asyncio.sleep(session.gap_timeout_ms / 1000.0)
        async with session.lock:
            if session.next_expected_seq != target_seq:
                return
            # Give up on target_seq
            session.dropped_seqs.add(target_seq)
            session.next_expected_seq += 1
            await self._drain_consecutive(session)
            self._ensure_gap_timer(session)

    async def _drain_consecutive(self, session: SessionState) -> None:
        while session.next_expected_seq in session.pending:
            entry = session.pending.pop(session.next_expected_seq)
            status, body = await self._execute_single_event(session, entry.event, entry.payload_str)
            if not entry.future.done():
                entry.future.set_result((status, body))

    async def _execute_single_event(
        self, session: SessionState, event: dict, p_str: str
    ) -> Tuple[int, dict]:
        seq = event["seq"]
        etype = event["type"]
        ev_ts = parse_ts(event["ts"])

        # Check when the sequence becomes executable, including buffered deliveries.
        if session.history and ev_ts <= session.history[-1][0]:
            return 400, {"error": "INVALID_FIELD"}

        # Non-money events
        if etype not in MONEY_TYPES:
            if etype == "RULES_UPDATE":
                try:
                    compiled = await compile_ruleset(event["rules"])
                    session.active_ruleset = compiled
                    status, body = 200, {
                        "decision": "ACK",
                        "reason_codes": ["NONE"],
                        "matched_rules": [],
                        "actions": [],
                    }
                except CompilationError:
                    status, body = 422, {"error": "COMPILATION_FAILED"}

                session.processed[seq] = (p_str, status, body)
                session.processed_events[seq] = event
                session.history.append((ev_ts, event))
                session.next_expected_seq = seq + 1
                return status, body

            if etype == "ANALYST_VERDICT":
                ref_seq = event["ref_seq"]
                verdict = event["verdict"]
                ref_event = session.processed_events.get(ref_seq)
                ref_resp = session.processed.get(ref_seq)

                if ref_event is not None:
                    # Confirmed fraud payee rule applies to any TRANSFER regardless of prior decision
                    if ref_event["type"] == "TRANSFER" and verdict == "FRAUD":
                        cp_id = ref_event["counterparty"]["account_id"]
                        session.confirmed_fraud_payees.add(cp_id)

                    # Release or capture open HOLD
                    if (
                        ref_resp is not None
                        and ref_resp[1] == 200
                        and ref_resp[2].get("decision") == "HOLD"
                        and session.hold_status.get(ref_seq) == "OPEN"
                    ):
                        session.hold_status[ref_seq] = "RESOLVED"
                        ref_acc = ref_event["account_id"]
                        ref_amt = ref_event["amount"]
                        if verdict == "FRAUD":
                            session.accounts[ref_acc]["balance"] += ref_amt
                        elif verdict == "LEGIT":
                            if ref_event["type"] == "TRANSFER" and ref_event["rail"] == "INTERNAL":
                                recv_acc = ref_event["counterparty"]["account_id"]
                                session.accounts[recv_acc]["balance"] += ref_amt

            body = {
                "decision": "ACK",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
            }
            session.processed[seq] = (p_str, 200, body)
            session.processed_events[seq] = event
            session.history.append((ev_ts, event))
            session.next_expected_seq = seq + 1
            return 200, body

        # --- Money Events Pipeline (Problem Statement §10.2) ---
        acc_id = event["account_id"]
        amt = event["amount"]
        acc = session.accounts[acc_id]

        # Step 1: Money coming in
        if etype in MONEY_IN_TYPES:
            acc["balance"] += amt
            body = {
                "decision": "APPROVE",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
                "balance_after": acc["balance"],
                "explanation": f"Approved incoming {etype} of {amt} Taka.",
            }
            session.processed[seq] = (p_str, 200, body)
            session.processed_events[seq] = event
            session.history.append((ev_ts, event))
            session.next_expected_seq = seq + 1
            return 200, body

        # Step 2: Frozen account
        if acc["frozen"]:
            body = {
                "decision": "DECLINE",
                "reason_codes": ["ACCOUNT_FROZEN"],
                "matched_rules": [],
                "actions": [],
                "balance_after": acc["balance"],
                "explanation": f"Declined because account {acc_id} is frozen.",
            }
            session.processed[seq] = (p_str, 200, body)
            session.processed_events[seq] = event
            session.history.append((ev_ts, event))
            session.next_expected_seq = seq + 1
            return 200, body

        # Step 3: Funds check
        if acc["balance"] < amt:
            body = {
                "decision": "DECLINE",
                "reason_codes": ["INSUFFICIENT_FUNDS"],
                "matched_rules": [],
                "actions": [],
                "balance_after": acc["balance"],
                "explanation": f"Declined due to insufficient balance ({acc['balance']} < {amt}).",
            }
            session.processed[seq] = (p_str, 200, body)
            session.processed_events[seq] = event
            session.history.append((ev_ts, event))
            session.next_expected_seq = seq + 1
            return 200, body

        # Step 4: Rule Engine
        ruleset = session.active_ruleset
        facts_response: dict[str, Any] = {}
        eval_cache: dict[str, Any] = {}

        if ruleset is not None:
            # Precompute all facts/features referenced by any enabled rule
            for fname in ruleset["referenced_facts"]:
                val = compute_fact_or_feature(
                    fname, event, session.history, session.accounts, session.confirmed_fraud_payees
                )
                facts_response[fname] = val
                eval_cache[fname] = val

            # Also ensure any event.* paths used in rules can be resolved
            matched_rules_objs = []
            for rule in ruleset["rules"]:
                if not rule["enabled"]:
                    continue
                self._populate_event_facts_in_cond(
                    rule["when"], event, session, eval_cache
                )
                if eval_condition(rule["when"], eval_cache):
                    matched_rules_objs.append(rule)
                    if rule["stop"]:
                        break

            if not matched_rules_objs:
                decision = ruleset["default"]["decision"]
                reason_codes = [ruleset["default"]["reason"]]
                matched_ids = []
                freeze_requested = False
            else:
                severity = {"APPROVE": 1, "HOLD": 2, "DECLINE": 3}
                decision = max(matched_rules_objs, key=lambda r: severity[r["then"]["decision"]])["then"]["decision"]
                matched_ids = [r["id"] for r in matched_rules_objs]
                raw_reasons = []
                for r in matched_rules_objs:
                    rsn = r["then"]["reason"]
                    if rsn not in raw_reasons:
                        raw_reasons.append(rsn)
                non_none = [r for r in raw_reasons if r != "NONE"]
                reason_codes = non_none if non_none else ["NONE"]
                freeze_requested = any(
                    r["then"]["decision"] == "DECLINE" and r["then"].get("freeze", False)
                    for r in matched_rules_objs
                )
        else:
            decision = "APPROVE"
            reason_codes = ["NONE"]
            matched_ids = []
            freeze_requested = False

        # Step 5: Hold Capacity Check
        if decision == "HOLD":
            hour_key = ev_ts.astimezone(DHAKA_TZ).strftime("%Y-%m-%dT%H")
            used = session.holds_per_hour.get(hour_key, 0)
            if used >= session.hold_capacity_per_hour:
                decision = "APPROVE"
                reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
                freeze_requested = False
            else:
                session.holds_per_hour[hour_key] = used + 1
                session.hold_status[seq] = "OPEN"

        # Step 6: Freeze
        actions = []
        if decision == "DECLINE" and freeze_requested:
            acc["frozen"] = True
            actions = [{"type": "FREEZE", "account_id": acc_id}]

        # Step 7: Apply Money Effect & Store
        if decision == "APPROVE":
            acc["balance"] -= amt
            if etype == "TRANSFER" and event["rail"] == "INTERNAL":
                recv_acc = event["counterparty"]["account_id"]
                session.accounts[recv_acc]["balance"] += amt
        elif decision == "HOLD":
            acc["balance"] -= amt

        facts_str = ", ".join(
            f"{k}={json.dumps(v)}" for k, v in facts_response.items()
        )
        explanation = f"{decision} by {', '.join(matched_ids) if matched_ids else 'default'} ({', '.join(reason_codes)}); facts: {facts_str}."

        body = {
            "decision": decision,
            "reason_codes": reason_codes,
            "matched_rules": matched_ids,
            "actions": actions,
            "balance_after": acc["balance"],
            "facts": facts_response,
            "explanation": explanation,
        }

        session.processed[seq] = (p_str, 200, body)
        session.processed_events[seq] = event
        session.history.append((ev_ts, event))
        session.next_expected_seq = seq + 1
        return 200, body

    def _populate_event_facts_in_cond(
        self, cond: dict, event: dict, session: SessionState, cache: dict[str, Any]
    ) -> None:
        if "all" in cond:
            for c in cond["all"]:
                self._populate_event_facts_in_cond(c, event, session, cache)
        elif "any" in cond:
            for c in cond["any"]:
                self._populate_event_facts_in_cond(c, event, session, cache)
        elif "not" in cond:
            self._populate_event_facts_in_cond(cond["not"], event, session, cache)
        elif "fact" in cond:
            fname = cond["fact"]
            if fname not in cache:
                cache[fname] = compute_fact_or_feature(
                    fname, event, session.history, session.accounts, session.confirmed_fraud_payees
                )

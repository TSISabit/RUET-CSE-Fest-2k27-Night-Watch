"""Replay Night Watch contest-spec cases against a local /decide service."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4


START = datetime.fromisoformat("2026-12-10T22:00:00+06:00")
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
NO_MEMO = object()
GRADED_FACTS = set("""
    account.balance txn.hour txn.geo_is_home txn.amount_pct_of_monthly_avg
    counterparty.is_new counterparty.first_seen_days counterparty.confirmed_fraud
    counterparty.mins_since_beneficiary_add
    f.agents_90m f.bills_20m f.card_30m f.card_cnt_5m f.card_count_10m
    f.card_max_120m f.card_max_30m f.card_txn_15m f.cash_count_60m f.cash_max_45m
    f.cashouts_10m f.cp_senders_30m f.cust_amt_60m f.dev_big_60m f.dev_fail_30m
    f.dev_people_60m f.devices_60m f.failed_25m f.last_memo f.last_out_memo
    f.last_reset_method f.mins_since_device_change f.mins_since_fail f.mins_since_login
    f.mins_since_out f.mins_since_reset f.mins_since_sim_swap f.new_device f.out_cnt_60m
    f.out_new_sum_90m f.out_sum_30m_inc f.payers_60m f.senders_15m f.senders_to_cp_60m
    f.small_card_10m f.tr_max_60m
""".split()) | {
    f"f.{name}_{window}m"
    for name, windows in (
        ("failed_logins", (20, 30, 45, 60)),
        ("out_count", (10, 15, 20, 25, 30)),
        ("out_sum", (15, 30, 60, 90)),
    )
    for window in windows
}


def stamp(seconds):
    return (START + timedelta(seconds=seconds)).isoformat()


def event(seq, kind, seconds=None, **fields):
    ts = stamp(seq - 1 if seconds is None else seconds)
    return {"seq": seq, "type": kind, "ts": ts, "received_at": ts, **fields}


def customer(number=1):
    return {
        "id": f"C-{number:03}",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 900,
        "last_active_days": 2,
        "avg_monthly_out": 20000,
        "home_geo": "Dhaka",
    }


def money(seq, kind, amount, seconds=None, account=1, **fields):
    return event(
        seq, kind, seconds, customer=customer(account), account_id=f"A-{account:03}",
        amount=amount, **fields,
    )


def transfer(seq, amount, seconds=None, account=1, payee="X-001", rail="NPSB",
             memo=NO_MEMO, **fields):
    return money(
        seq, "TRANSFER", amount, seconds, account, rail=rail, device_id="D-001",
        geo="Dhaka", counterparty={
            "account_id": payee, "bank": "Example Bank", "name": "Alice",
            "first_seen": None,
        }, **({} if memo is NO_MEMO else {"memo": memo}), **fields,
    )


def card(seq, amount, seconds=None, account=1, card_id="CARD-001"):
    return money(seq, "CARD_TXN", amount, seconds, account, card_id=card_id,
                 merchant={"id": "M-001", "category": "GROCERY", "country": "BD"},
                 entry_mode="ONLINE")


def login(seq, seconds=None, account=1, success=False):
    return event(seq, "LOGIN", seconds, customer=customer(account),
                 device_id="D-001", geo="Dhaka", success=success)


def rule(condition, action="hold it with no fraud reason", *, rule_id="R-1",
         priority=10, enabled=True, stop="keep checking the rest"):
    return {"id": rule_id, "priority": priority, "enabled": enabled,
            "text": f"If {condition}, {action}, and {stop}."}


def ruleset(*rules, version="V-1", default="APPROVE", reason="NONE"):
    return {"version": version, "default": {"decision": default, "reason": reason},
            "rules": list(rules)}


def start(*balances, rules=None, capacity=8):
    return event(1, "SESSION_START", config={
        "night_start": stamp(0), "night_end": stamp(6 * 3600),
        "gap_timeout_ms": 1500, "hold_capacity_per_hour": capacity,
        "accounts": [
            {"account_id": f"A-{i:03}", "customer_id": f"C-{i:03}", "balance": balance}
            for i, balance in enumerate(balances, 1)
        ],
        "rules": ruleset() if rules is None else rules,
    })


def update(seq, rules, seconds=None):
    return event(seq, "RULES_UPDATE", seconds, rules=rules)


def decision(value, balance, *, matches=(), facts=None, reason="NONE", actions=None):
    return {"decision": value, "reason_codes": [reason], "matched_rules": list(matches),
            "actions": [] if actions is None else actions, "balance_after": balance,
            "facts": {} if facts is None else facts}


def send(label, request, body=ACK, *, status=200, night="A", exact_replay=None):
    step = {"label": label, "night": night, "request": request,
            "expected_status": status, "expected_body": body}
    if exact_replay is not None:
        step["exact_replay_of"] = exact_replay
    return step


def case(case_id, title, *steps):
    return {"id": case_id, "title": title, "steps": list(steps)}


OUTGOING = "outgoing payments (transfers, MFS cash-outs, card payments or bill payments)"
CONFIRMED_PAYEE = "the payee has been confirmed as a fraudster"
CURLY_STOP = "don’t check any further rules"


def spec_cases():
    primary_or = ruleset(rule(
        "any one of these: the amount is at least 1000, or the available balance is at least 8000"
    ))
    typed_list = ruleset(rule('the amount is one of these: the string "7000", 7000'))
    unsupported = ruleset(rule(
        "the number of earlier failed logins by the same customer in the 35 minutes "
        "before this event is missing or null"
    ))
    last_count = ruleset(rule(
        f"the number of earlier {OUTGOING} from the same account in the last 10 minutes "
        "before this event is at least 1"
    ))
    count_card_15 = ruleset(rule(
        "the number of earlier card payments of the same card in the 15 minutes "
        "before this event is at least 1"
    ))
    count_card_10 = ruleset(rule(
        "the number of earlier card payments of the same card in the 10 minutes "
        "before this event is at least 100"
    ))
    payee_name = ruleset(rule('the payee\'s name is equal to "Alice"'))
    memo_outcome = ruleset(rule('the memo is equal to "hold music"', "approve it with no fraud reason"))
    memo_operator = ruleset(rule('the memo is equal to "more than 3 cups"'))
    merchant_missing = ruleset(rule("the merchant's category is missing or null",
                                    "approve it with no fraud reason"))
    plain_stop = rule("the amount is at least 100", stop="don't check any further rules")
    curly_stop = rule("the amount is at least 100", stop=CURLY_STOP)
    fallback = ruleset(curly_stop, default="HOLD", reason="MULE_ACTIVITY")
    empty_all = ruleset(rule("all of an empty list of conditions are met, which is always true"))

    early_receipt = login(2, 10)
    early_receipt["received_at"] = stamp(9)
    utc_times = login(2, 10)
    utc_times["ts"] = datetime.fromisoformat(utc_times["ts"]).astimezone(timezone.utc).isoformat()
    reversed_time = login(3, 9)

    return [
        case("B01", "Any-of with a comma and one true child",
             send("open night", start(9000, rules=primary_or)),
             send("amount false, balance true", transfer(2, 500),
                  decision("HOLD", 8500, matches=("R-1",), facts={"account.balance": 9000}))),
        case("B02", "Membership preserves the numeric element in a mixed-type list",
             send("open night", start(10000, rules=typed_list)),
             send("numeric 7000", transfer(2, 7000), decision("HOLD", 3000, matches=("R-1",))),
             send("unlisted number", transfer(3, 600), decision("APPROVE", 2400))),
        case("B03", "A 35-minute failed-login count is undefined",
             send("open night", start(10000, rules=unsupported)),
             send("prior failed login", login(2, 60)),
             send("missing feature matches", transfer(3, 500, 180),
                  decision("HOLD", 9500, matches=("R-1",)))),
        case("B04", "An outgoing count uses the requested 10-minute window",
             send("open night", start(10000)),
             send("debit outside window", transfer(2, 100, 60), decision("APPROVE", 9900)),
             send("activate the count", update(3, last_count, 1000)),
             send("20 minutes since debit", transfer(4, 100, 1260),
                  decision("APPROVE", 9800, facts={"f.out_count_10m": 0}))),
        case("B05", "15-minute card window includes its exact lower boundary",
             send("open night", start(10000, rules=count_card_15)),
             send("first card payment", card(2, 200, 60),
                  decision("APPROVE", 9800, facts={"f.card_txn_15m": 0})),
             send("same card at +15m", card(3, 300, 960),
                  decision("HOLD", 9500, matches=("R-1",), facts={"f.card_txn_15m": 1}))),
        case("B06", "A threshold of 100 preserves the ordinary card counter",
             send("open night", start(10000, rules=count_card_10)),
             send("seed with amount above 100", card(2, 150, 60),
                  decision("APPROVE", 9850, facts={"f.card_count_10m": 0})),
             send("one prior card payment", card(3, 200, 120),
                  decision("APPROVE", 9650, facts={"f.card_count_10m": 1}))),
        case("B07", "Quoted memo content preserves the stated outcome",
             send("open night", start(10000, rules=memo_outcome)),
             send("memo matches quoted text", transfer(2, 100, memo="hold music"),
                  decision("APPROVE", 9900, matches=("R-1",)))),
        case("B08", "Quoted comparator words remain literal text",
             send("open night", start(10000, rules=memo_operator)),
             send("memo matches quoted text", transfer(2, 100, memo="more than 3 cups"),
                  decision("HOLD", 9900, matches=("R-1",)))),
        case("B09", "Payee name is a defined keyword",
             send("open night", start(10000, rules=payee_name)),
             send("payee named Alice", transfer(2, 100),
                  decision("HOLD", 9900, matches=("R-1",)))),
        case("B10", "Extra merchant block on a transfer is ignored",
             send("open night", start(10000, rules=merchant_missing)),
             send("transfer carrying an extra merchant block", transfer(
                 2, 100, merchant={"id": "M-001", "category": "GROCERY", "country": "BD"}
             ), decision("APPROVE", 9900, matches=("R-1",)))),
        case("B11", "A typographic apostrophe in the documented stop phrase compiles",
             send("open with straight-apostrophe control", start(10000, rules=ruleset(plain_stop))),
             send("update uses the documented typographic apostrophe",
                  update(2, ruleset(curly_stop, version="V-2")))),
        case("B12", "Starting ruleset default survives a failed compilation",
             send("startup with non-APPROVE default", start(10000, rules=fallback)),
             send("amount below the rule threshold", transfer(2, 50),
                  decision("HOLD", 9950, reason="MULE_ACTIVITY"))),
        case("B13", "Received timestamp earlier than event timestamp",
             send("open night", start(10000)),
             send("reject early receipt", early_receipt, {"error": "INVALID_FIELD"}, status=400),
             send("fixed event reuses seq", login(2, 10))),
        case("B14", "Timestamps use the contract's +06:00 offset",
             send("open night", start(10000)),
             send("reject UTC-formatted event", utc_times, {"error": "INVALID_FIELD"}, status=400),
             send("fixed event reuses seq", login(2, 10))),
        case("B15", "Event timestamps increase with sequence",
             send("open night", start(10000)),
             send("accept seq 2 at 22:00:10", login(2, 10)),
             send("reject seq 3 at 22:00:09", reversed_time, {"error": "INVALID_FIELD"}, status=400),
             send("fixed event reuses seq", login(3, 11))),
        case("B16", "The documented empty all group is true",
             send("open night", start(10000, rules=empty_all)),
             send("empty conjunction matches", transfer(2, 50),
                  decision("HOLD", 9950, matches=("R-1",)))),
    ]


def hard_cases():
    history_rule = ruleset(rule(
        f"the number of earlier {OUTGOING} from the same account in the 10 minutes "
        "before this event is at least 2"
    ))
    earlier = transfer(2, 400, 60)
    declined = transfer(3, 9999, 61)
    invalid = transfer(4, 0, 62)
    halt_rule = rule("the amount is at least 100", "decline it as card testing and freeze the account",
                     stop="don't check any further rules", rule_id="A", priority=10)
    late_rule = rule("the available balance is at least 1", rule_id="B", priority=10)
    disabled = rule("the hour in Dhaka is at least 1", enabled=False, rule_id="C")
    ledger_rule = ruleset(rule("the amount is at least 100"))
    internal = transfer(2, 300, 3540, payee="A-002", rail="INTERNAL")
    fraud_rule = ruleset(rule(CONFIRMED_PAYEE, "hold it as mule activity"))
    verdict = event(3, "ANALYST_VERDICT", 120, ref_seq=2, verdict="FRAUD")
    nfc = ruleset(rule('the memo contains any of these, ignoring case: "CAFÉ"'),
                 rule('the memo is not equal to "other"', rule_id="NEQ"))
    missing = ruleset(rule('it is not the case that the memo is not equal to "other"'))
    missing_seq = login(2, 1)
    percent = ruleset(rule(
        "the amount as a percent of the customer's average monthly outgoing amount is at least 500000000000"
    ))
    below_percent = transfer(2, 4_999_999_999)
    equal_percent = transfer(3, 5_000_000_000)
    for request in (below_percent, equal_percent):
        request["customer"]["avg_monthly_out"] = 0

    rush = []
    for seq in range(2, 32):
        allowed = seq <= 11
        rush.append(send(
            f"rush seq {seq}", transfer(seq, 100),
            decision("APPROVE" if allowed else "DECLINE",
                     max(0, 1000 - (seq - 1) * 100),
                     reason="NONE" if allowed else "INSUFFICIENT_FUNDS"),
        ))
    rush.reverse()

    return [
        case("H01", "History spans rules updates, includes declined payments and excludes duplicates",
             send("open night", start(1000)),
             send("approved debit at 22:01:00", earlier, decision("APPROVE", 600)),
             send("declined debit at 22:01:01", declined,
                  decision("DECLINE", 600, reason="INSUFFICIENT_FUNDS")),
             send("invalid debit does not take seq 4", invalid, {"error": "INVALID_FIELD"}, status=400),
             send("activate history rule on seq 4", update(4, history_rule, 63)),
             send("replay seq 2 verbatim", earlier, decision("APPROVE", 600),
                  exact_replay="approved debit at 22:01:00"),
             send("both events at or inside cutoff", transfer(5, 100, 660),
                  decision("HOLD", 500, matches=("R-1",), facts={"f.out_count_10m": 2})),
             send("first debit is one second outside cutoff", transfer(6, 100, 661),
                  decision("HOLD", 400, matches=("R-1",), facts={"f.out_count_10m": 2}))),
        case("H02", "Stop, tied priority, fact echo, and freeze pipeline",
             send("open night with B listed before A", start(1000, rules=ruleset(late_rule, halt_rule, disabled))),
             send("stop at A, echo B's fact", card(2, 150), decision(
                 "DECLINE", 1000, matches=("A",), facts={"account.balance": 1000},
                 reason="CARD_TESTING", actions=[{"type": "FREEZE", "account_id": "A-001"}]
             )),
             send("salary credits frozen account", money(3, "SALARY_CREDIT", 400, source="Employer"),
                  decision("APPROVE", 1400)),
             send("freeze runs before funds check", transfer(4, 2000),
                  decision("DECLINE", 1400, reason="ACCOUNT_FROZEN"))),
        case("H03", "Internal capture, no quota refund, and Dhaka hour rollover",
             send("open funded sender and empty receiver", start(1000, 0, rules=ledger_rule, capacity=1)),
             send("reserve internal transfer", internal, decision("HOLD", 700, matches=("R-1",))),
             send("receiver still has zero", transfer(3, 5, 3550, account=2),
                  decision("DECLINE", 0, reason="INSUFFICIENT_FUNDS")),
             send("capture credits receiver", event(4, "ANALYST_VERDICT", 3560, ref_seq=2, verdict="LEGIT")),
             send("repeat verdict", event(5, "ANALYST_VERDICT", 3570, ref_seq=2, verdict="LEGIT")),
             send("receiver spends 50; capture happened once", transfer(6, 50, 3580, account=2),
                  decision("APPROVE", 250)),
             send("same-hour quota still used", transfer(7, 100, 3599),
                  decision("APPROVE", 600, matches=("R-1",), reason="HOLD_CAPACITY_EXCEEDED")),
             send("23:00 Dhaka resets quota", transfer(8, 100, 3600),
                  decision("HOLD", 500, matches=("R-1",))),
             send("retry old transfer returns its old balance", internal,
                  decision("HOLD", 700, matches=("R-1",)), exact_replay="reserve internal transfer")),
        case("H04", "Fraud verdict on an approved transfer updates another sender's payee fact",
             send("open night", start(1000, 1000, rules=fraud_rule)),
             send("first sender pays unconfirmed payee", transfer(2, 100, 60),
                  decision("APPROVE", 900, facts={"counterparty.confirmed_fraud": False})),
             send("analyst labels payee", verdict),
             send("another sender sees confirmed payee", transfer(4, 100, 180, account=2),
                  decision("HOLD", 900, matches=("R-1",), reason="MULE_ACTIVITY",
                           facts={"counterparty.confirmed_fraud": True})),
             send("first approved debit was not refunded", money(5, "SALARY_CREDIT", 10, 240,
                                                                 source="Employer"),
                  decision("APPROVE", 910))),
        case("H05", "30 concurrent requests settle by sequence and preserve session isolation",
             send("open rush night", start(1000)),
             send("open isolated night with same account", start(1000), night="B"),
             {"parallel": rush, "stagger_ms": 2},
             send("isolated night can still spend opening funds", transfer(2, 1000),
                  decision("APPROVE", 0), night="B"),
             send("old response retains original post-debit balance", transfer(2, 100),
                  decision("APPROVE", 900), exact_replay="rush seq 2")),
        case("H06", "One sequence gap, buffered duplicate, then late arrival",
             send("open night", start(1000)),
             {"parallel": [
                 send("buffer seq 3", transfer(3, 100), decision("APPROVE", 900)),
                 send("same seq 3 while buffered", transfer(3, 100), decision("APPROVE", 900),
                      exact_replay="buffer seq 3"),
             ], "stagger_ms": 40, "expected_min_ms": 1250},
             {"sleep_seconds": 4.05},
             send("late seq 2 is stale", missing_seq, {"error": "STALE_SEQ"}, status=409),
             send("ledger reflects one debit", transfer(4, 20), decision("APPROVE", 880))),
        case("H07", "NFC with lowercase matching, strict missing values, and negation",
             send("open night", start(1000, rules=nfc)),
             send("decomposed lowercase accent matches", transfer(2, 50, memo="cafe\u0301"),
                  decision("HOLD", 950, matches=("NEQ", "R-1"))),
             send("null is false for contains and neq", transfer(3, 50, memo=None),
                  decision("APPROVE", 900)),
             send("activate negated neq", update(4, missing)),
             send("omitted memo makes negated neq true", transfer(5, 50),
                  decision("HOLD", 850, matches=("R-1",)))),
        case("H08", "Large integers, zero monthly average, and the exact percentage boundary",
             send("open night", start(11_000_000_000, rules=percent)),
             send("one Taka below the boundary", below_percent,
                  decision("APPROVE", 6_000_000_001,
                           facts={"txn.amount_pct_of_monthly_avg": 499_999_999_900})),
             send("exactly at the boundary", equal_percent,
                  decision("HOLD", 1_000_000_001, matches=("R-1",),
                           facts={"txn.amount_pct_of_monthly_avg": 500_000_000_000}))),
    ]


def post(port, sessions, step):
    payload = {"session_id": sessions[step["night"]], **step["request"]}
    req = Request(f"http://127.0.0.1:{port}/decide", data=json.dumps(payload).encode("utf-8"),
                  headers={"Content-Type": "application/json"}, method="POST")
    started = time.monotonic()
    try:
        with build_opener(ProxyHandler({})).open(req, timeout=8) as response:
            status, raw = response.status, response.read()
    except HTTPError as error:
        with error:
            status, raw = error.code, error.read()
    except (OSError, URLError) as error:
        return {"status": None, "body": str(error), "ms": round((time.monotonic() - started) * 1000)}
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        body = raw.decode("utf-8", errors="replace")
    return {"status": status, "body": body, "ms": round((time.monotonic() - started) * 1000)}


def same_json(left, right):
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def response_field(body, field, default):
    value = body.get(field, default)
    if field == "facts" and isinstance(value, dict):
        return {name: fact for name, fact in value.items()
                if name in GRADED_FACTS or name.startswith("event.")}
    return value


def compare(step, observed, history, min_ms=None):
    differences = {}
    if observed["status"] != step["expected_status"]:
        differences["status"] = [step["expected_status"], observed["status"]]
    expected = step["expected_body"]
    body = observed["body"]
    if not isinstance(body, dict):
        differences["body"] = [expected, body]
        return differences
    if "error" in expected and not same_json(body, expected):
        differences["body"] = [expected, body]
    elif "error" not in expected and observed["status"] != step["expected_status"]:
        differences["body"] = [expected, body]
    elif "error" not in expected:
        skips_rules = (
            step["request"]["type"] in {"SALARY_CREDIT", "REMITTANCE_IN"}
            or expected["reason_codes"][0] in {"ACCOUNT_FROZEN", "INSUFFICIENT_FUNDS"}
        )
        for key, wanted in expected.items():
            default = {} if key == "facts" and skips_rules else "<omitted>"
            got = response_field(body, key, default)
            if not same_json(wanted, got):
                differences[key] = [wanted, got]
        if "balance_after" in expected:
            explanation = body.get("explanation")
            if not isinstance(explanation, str) or not explanation.strip():
                differences["explanation"] = ["nonempty string", explanation]
        else:
            for key, wanted in (("balance_after", None), ("facts", {})):
                got = response_field(body, key, wanted)
                if not same_json(wanted, got):
                    differences[key] = [wanted, got]
    previous_label = step.get("exact_replay_of")
    if previous_label:
        previous = history[previous_label]
        if observed["status"] != previous["status"] or not same_json(body, previous["body"]):
            differences["exact_replay"] = [previous["body"], body]
    if min_ms is not None and observed["ms"] < min_ms:
        differences["elapsed_ms"] = [f"at least {min_ms} ms", observed["ms"]]
    return differences


def run(case_data, port):
    token = uuid4().hex[:10]
    sessions = {night: f"S-{case_data['id']}-{night}-{token}" for night in ("A", "B")}
    rows, history = [], {}
    for step in case_data["steps"]:
        if "sleep_seconds" in step:
            time.sleep(step["sleep_seconds"])
            continue
        group = step.get("parallel", [step])
        if "parallel" in step:
            futures = []
            with ThreadPoolExecutor(max_workers=len(group)) as pool:
                for index, request in enumerate(group):
                    if index:
                        time.sleep(step["stagger_ms"] / 1000)
                    futures.append(pool.submit(post, port, sessions, request))
                observations = [future.result() for future in futures]
        else:
            observations = [post(port, sessions, step)]
        for request, observed in zip(group, observations):
            differences = compare(request, observed, history, step.get("expected_min_ms"))
            label = request["label"]
            rows.append({"label": label, "actual": observed, "differences": differences})
            history[label] = observed
    return {"id": case_data["id"], "title": case_data["title"], "results": rows,
            "passed": all(not row["differences"] for row in rows)}


def show(case_data):
    rendered = deepcopy(case_data)
    for step in rendered["steps"]:
        for request in step.get("parallel", [step]):
            if "request" in request:
                session = f"S-{rendered['id']}-{request['night']}-MANUAL"
                request["request"] = {"session_id": session, **request["request"]}
    return rendered


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000, help="Local server port")
    parser.add_argument("--case", action="append", help="Case ID such as B01 or H05. Repeat to select several.")
    parser.add_argument("--list", action="store_true", help="List available cases")
    parser.add_argument("--show", action="store_true", help="Print exact requests and expected JSON")
    parser.add_argument("--json", action="store_true", help="Print all results as JSON")
    args = parser.parse_args()
    cases = {entry["id"]: entry for entry in spec_cases() + hard_cases()}
    requested = [value.upper() for value in args.case] if args.case else list(cases)
    if unknown := set(requested).difference(cases):
        parser.error(f"Unknown case ID(s): {', '.join(sorted(unknown))}")
    selected = [cases[case_id] for case_id in requested]
    if args.list:
        for entry in selected:
            print(f"{entry['id']}  {entry['title']}")
        return 0
    if args.show:
        print(json.dumps([show(entry) for entry in selected], ensure_ascii=True, indent=2))
        return 0
    results = [run(entry, args.port) for entry in selected]
    if args.json:
        print(json.dumps(results, ensure_ascii=True, indent=2))
    else:
        for result in results:
            print(f"{'PASS' if result['passed'] else 'FAIL'} {result['id']}  {result['title']}")
            for row in result["results"]:
                for field, (expected, actual) in row["differences"].items():
                    print(f"  {row['label']} / {field}: expected {expected!r}, got {actual!r}")
        print(f"\n{sum(r['passed'] for r in results)}/{len(results)} cases passed")
    return 0 if all(res["passed"] for res in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

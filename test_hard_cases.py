import concurrent.futures
import json
import time
import unicodedata
import urllib.error
import urllib.request

BASE_URL = "http://127.0.0.1:8000"


def post_decide(payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}/decide",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw}
        return e.code, body


def make_customer(cid="C-101", home="Dhaka"):
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 900,
        "last_active_days": 2,
        "avg_monthly_out": 20000,
        "home_geo": home,
    }


def make_transfer(sid, seq, ts, account_id, amount, cp_id="X-500", first_seen=None, memo=None, rail="NPSB"):
    ev = {
        "session_id": sid,
        "seq": seq,
        "ts": ts,
        "received_at": ts,
        "type": "TRANSFER",
        "customer": make_customer(f"C-{account_id.split('-')[1]}"),
        "account_id": account_id,
        "amount": amount,
        "rail": rail,
        "device_id": "D-01",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": cp_id,
            "bank": "Pubali Bank",
            "name": "Test Payee",
            "first_seen": first_seen,
        },
    }
    if memo is not None:
        ev["memo"] = memo
    return ev


# ---------------------------------------------------------
# TEST 1: OOO Wave + Gap Timeout (1500ms) + Dropped Event + STALE_SEQ
# ---------------------------------------------------------
def test_1_ooo_and_stale_seq():
    print("\n[TEST 1] OOO Wave, Gap Timeout (1500ms), Dropped Event & STALE_SEQ...")
    sid = "HARD-S1"
    start = {
        "session_id": sid,
        "seq": 1,
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-101", "customer_id": "C-101", "balance": 50000}],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-SIM",
                        "priority": 10,
                        "enabled": True,
                        "text": "If the customer's SIM was swapped 60 minutes ago or less, decline it as an account takeover, and don't check any further rules.",
                    }
                ],
            },
        },
    }
    st, _ = post_decide(start)
    assert st == 200, f"Expected 200 on start, got {st}"

    # Send seq=3 BEFORE seq=2 (OOO wave)
    ev2 = {
        "session_id": sid,
        "seq": 2,
        "ts": "2026-12-10T22:02:00+06:00",
        "received_at": "2026-12-10T22:02:05+06:00",
        "type": "SIM_SWAP",
        "customer": make_customer("C-101"),
    }
    ev3 = make_transfer(sid, 3, "2026-12-10T22:05:00+06:00", "A-101", 10000)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f3 = ex.submit(post_decide, ev3)
        time.sleep(0.08)  # 80ms stagger (< 1500ms gap timeout)
        f2 = ex.submit(post_decide, ev2)
        st2, body2 = f2.result()
        st3, body3 = f3.result()

    assert st2 == 200 and body2["decision"] == "ACK", f"seq=2 failed: {st2} {body2}"
    assert st3 == 200 and body3["decision"] == "DECLINE", f"OOO ordering failed! seq=3 got: {body3}"
    assert body3["facts"].get("f.mins_since_sim_swap") == 3, f"Wrong mins_since_sim_swap: {body3['facts']}"

    # Drop seq=4 completely, send seq=5 -> must wait ~1.5s then succeed
    t0 = time.time()
    ev5 = make_transfer(sid, 5, "2026-12-10T22:10:00+06:00", "A-101", 5000)
    st5, body5 = post_decide(ev5)
    elapsed = time.time() - t0
    assert st5 == 200 and body5["decision"] == "DECLINE", f"seq=5 failed after gap: {st5} {body5}"
    assert elapsed >= 1.3, f"Did not wait for gap_timeout_ms! Elapsed: {elapsed:.2f}s"

    # Now send late seq=4 -> must return 409 STALE_SEQ
    ev4_late = {
        "session_id": sid,
        "seq": 4,
        "ts": "2026-12-10T22:07:00+06:00",
        "received_at": "2026-12-10T22:15:00+06:00",
        "type": "LOGIN",
        "customer": make_customer("C-101"),
        "device_id": "D-01",
        "geo": "Dhaka",
        "success": True,
    }
    st4, body4 = post_decide(ev4_late)
    assert st4 == 409 and body4.get("error") == "STALE_SEQ", f"Expected 409 STALE_SEQ, got {st4} {body4}"
    print("  -> PASSED!")


# ---------------------------------------------------------
# TEST 2: Idempotency Across RULES_UPDATE & PAYLOAD_MISMATCH
# ---------------------------------------------------------
def test_2_idempotency_and_mismatch():
    print("\n[TEST 2] Idempotency Across Rules Update & PAYLOAD_MISMATCH...")
    sid = "HARD-S2"
    post_decide({
        "session_id": sid,
        "seq": 1,
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-201", "customer_id": "C-201", "balance": 40000}],
            "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        },
    })

    ev2 = make_transfer(sid, 2, "2026-12-10T22:05:00+06:00", "A-201", 10000)
    st2, body2 = post_decide(ev2)
    assert st2 == 200 and body2["decision"] == "APPROVE" and body2["balance_after"] == 30000

    # Update rules to DECLINE + FREEZE all transfers
    st3, _ = post_decide({
        "session_id": sid,
        "seq": 3,
        "ts": "2026-12-10T22:06:00+06:00",
        "received_at": "2026-12-10T22:06:00+06:00",
        "type": "RULES_UPDATE",
        "rules": {
            "version": "R-2",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{
                "id": "R-ALL",
                "priority": 1,
                "enabled": True,
                "text": 'If the event type is equal to "TRANSFER", decline it as mule activity and freeze the account, and don\'t check any further rules.',
            }],
        },
    })
    assert st3 == 200

    # Duplicate of seq=2 MUST return original APPROVE & balance_after=30000 (not 20000, not DECLINE)
    st2_dup, body2_dup = post_decide(ev2)
    assert st2_dup == 200 and body2_dup == body2, f"Idempotency broken! Got {body2_dup} vs {body2}"

    # Modified payload on seq=2 MUST return 409 PAYLOAD_MISMATCH
    ev2_tampered = make_transfer(sid, 2, "2026-12-10T22:05:00+06:00", "A-201", 10001)
    st2_mis, body2_mis = post_decide(ev2_tampered)
    assert st2_mis == 409 and body2_mis.get("error") == "PAYLOAD_MISMATCH", f"Expected PAYLOAD_MISMATCH, got {st2_mis} {body2_mis}"
    print("  -> PASSED!")


# ---------------------------------------------------------
# TEST 3: Validation Errors (400) Must NOT Consume seq
# ---------------------------------------------------------
def test_3_validation_does_not_consume_seq():
    print("\n[TEST 3] 400 Validation Errors Do Not Consume seq...")
    sid = "HARD-S3"
    post_decide({
        "session_id": sid,
        "seq": 1,
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-301", "customer_id": "C-301", "balance": 20000}],
            "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        },
    })

    # 1. Missing field on seq=2
    bad_missing = make_transfer(sid, 2, "2026-12-10T22:01:00+06:00", "A-301", 5000)
    del bad_missing["amount"]
    st, body = post_decide(bad_missing)
    assert st == 400 and body.get("error") == "MISSING_FIELD", f"Got {st} {body}"

    # 2. Invalid amount on seq=2
    bad_invalid = make_transfer(sid, 2, "2026-12-10T22:01:00+06:00", "A-301", -100)
    st, body = post_decide(bad_invalid)
    assert st == 400 and body.get("error") == "INVALID_FIELD", f"Got {st} {body}"

    # 3. Unknown account on seq=2
    bad_acc = make_transfer(sid, 2, "2026-12-10T22:01:00+06:00", "A-999", 5000)
    st, body = post_decide(bad_acc)
    assert st == 400 and body.get("error") == "UNKNOWN_ACCOUNT", f"Got {st} {body}"

    # 4. Now valid seq=2 MUST succeed!
    valid_ev2 = make_transfer(sid, 2, "2026-12-10T22:01:00+06:00", "A-301", 5000)
    st, body = post_decide(valid_ev2)
    assert st == 200 and body["decision"] == "APPROVE" and body["balance_after"] == 15000, f"Valid seq=2 failed after 400s: {st} {body}"
    print("  -> PASSED!")


# ---------------------------------------------------------
# TEST 4: Hold Capacity, Hour Rollover, INTERNAL Transfer & Analyst Verdict
# ---------------------------------------------------------
def test_4_hold_capacity_internal_and_verdict():
    print("\n[TEST 4] Hold Capacity, Hour Rollover, INTERNAL Transfer & Analyst Verdict...")
    sid = "HARD-S4"
    post_decide({
        "session_id": sid,
        "seq": 1,
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 1,
            "gap_timeout_ms": 1500,
            "accounts": [
                {"account_id": "A-401", "customer_id": "C-401", "balance": 100000},
                {"account_id": "A-402", "customer_id": "C-402", "balance": 10000},
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-CF",
                        "priority": 5,
                        "enabled": True,
                        "text": 'If the event type is equal to "TRANSFER" and the payee is confirmed as a fraudster, decline it as mule activity, and don\'t check any further rules.',
                    },
                    {
                        "id": "R-HOLD",
                        "priority": 10,
                        "enabled": True,
                        "text": 'If the event type is equal to "TRANSFER", hold it for the analysts as mule activity, and keep checking the rest.',
                    },
                ],
            },
        },
    })

    # seq=2 (22:15): INTERNAL transfer A-401 -> A-402 (30,000) -> HOLD (uses 1/1 capacity for hour 22)
    st, b2 = post_decide(make_transfer(sid, 2, "2026-12-10T22:15:00+06:00", "A-401", 30000, cp_id="A-402", rail="INTERNAL"))
    assert st == 200 and b2["decision"] == "HOLD" and b2["balance_after"] == 70000, f"seq=2 failed: {b2}"

    # seq=3 (22:20): Capacity exhausted -> HOLD becomes APPROVE with HOLD_CAPACITY_EXCEEDED
    st, b3 = post_decide(make_transfer(sid, 3, "2026-12-10T22:20:00+06:00", "A-401", 20000, cp_id="X-777"))
    assert st == 200 and b3["decision"] == "APPROVE" and b3["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"], f"seq=3 failed: {b3}"
    assert b3["matched_rules"] == ["R-HOLD"] and b3["balance_after"] == 50000

    # seq=4 (22:25): ANALYST_VERDICT LEGIT on seq=2 -> A-402 now gets +30,000 (total 40,000)!
    st, b4 = post_decide({
        "session_id": sid,
        "seq": 4,
        "ts": "2026-12-10T22:25:00+06:00",
        "received_at": "2026-12-10T22:25:00+06:00",
        "type": "ANALYST_VERDICT",
        "ref_seq": 2,
        "verdict": "LEGIT",
    })
    assert st == 200 and b4["decision"] == "ACK"

    # seq=5 (23:05 - NEW HOUR 23!): Capacity resets! Transfer to X-888 gets HOLD
    st, b5 = post_decide(make_transfer(sid, 5, "2026-12-10T23:05:00+06:00", "A-401", 10000, cp_id="X-888"))
    assert st == 200 and b5["decision"] == "HOLD" and b5["balance_after"] == 40000, f"seq=5 failed: {b5}"

    # seq=6 (23:10): ANALYST_VERDICT FRAUD on seq=5 -> releases 10,000 back to A-401 (50,000) & marks X-888 confirmed_fraud!
    post_decide({
        "session_id": sid,
        "seq": 6,
        "ts": "2026-12-10T23:10:00+06:00",
        "received_at": "2026-12-10T23:10:00+06:00",
        "type": "ANALYST_VERDICT",
        "ref_seq": 5,
        "verdict": "FRAUD",
    })

    # seq=7 (23:15): Transfer to X-888 again -> R-CF triggers DECLINE & balance_after=50000!
    st, b7 = post_decide(make_transfer(sid, 7, "2026-12-10T23:15:00+06:00", "A-401", 5000, cp_id="X-888"))
    assert st == 200 and b7["decision"] == "DECLINE" and b7["matched_rules"] == ["R-CF"], f"seq=7 failed: {b7}"
    assert b7["balance_after"] == 50000 and b7["facts"].get("counterparty.confirmed_fraud") is True
    print("  -> PASSED!")


# ---------------------------------------------------------
# TEST 5: Priority Tie-Break, Disabled Rules, Unknown Facts, FREEZE & Money-In
# ---------------------------------------------------------
def test_5_rule_ordering_freeze_and_money_in():
    print("\n[TEST 5] Priority Tie-Break, Disabled Rule, Unknown Fact, FREEZE & Money-In...")
    sid = "HARD-S5"
    post_decide({
        "session_id": sid,
        "seq": 1,
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-501", "customer_id": "C-501", "balance": 20000}],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-B",
                        "priority": 10,
                        "enabled": True,
                        "text": "If the amount is at least 1000 Taka, hold it for the analysts as card testing, and keep checking the rest.",
                    },
                    {
                        "id": "R-A",
                        "priority": 10,
                        "enabled": True,
                        "text": "If the amount is 1000 Taka or more, approve it with no fraud reason, and keep checking the rest.",
                    },
                    {
                        "id": "R-DISABLED",
                        "priority": 1,
                        "enabled": False,
                        "text": "If the number of earlier card payments of the same card in the 5 minutes before this event is 1 or more, decline it as card testing, and don't check any further rules.",
                    },
                    {
                        "id": "R-UNKNOWN",
                        "priority": 15,
                        "enabled": True,
                        "text": "If the customer's external fraud risk score is more than 50, decline it as card testing, and don't check any further rules.",
                    },
                    {
                        "id": "R-FREEZE",
                        "priority": 20,
                        "enabled": True,
                        "text": "If the amount is 5000 Taka or more, decline it as an account takeover and freeze the account, and don't check any further rules.",
                    },
                ],
            },
        },
    })

    # seq=2: Transfer 6000 -> R-A then R-B then R-FREEZE -> DECLINE + FREEZE
    st, b2 = post_decide(make_transfer(sid, 2, "2026-12-10T22:05:00+06:00", "A-501", 6000))
    assert st == 200 and b2["decision"] == "DECLINE", f"seq=2 failed: {b2}"
    assert b2["matched_rules"] == ["R-A", "R-B", "R-FREEZE"], f"Wrong tie-break order: {b2['matched_rules']}"
    assert b2["actions"] == [{"type": "FREEZE", "account_id": "A-501"}], f"Missing FREEZE action: {b2['actions']}"
    assert "f.card_cnt_5m" not in b2["facts"], f"Disabled rule fact leaked into facts: {b2['facts']}"

    # seq=3: REMITTANCE_IN into FROZEN account MUST still credit!
    st, b3 = post_decide({
        "session_id": sid,
        "seq": 3,
        "ts": "2026-12-10T22:06:00+06:00",
        "received_at": "2026-12-10T22:06:00+06:00",
        "type": "REMITTANCE_IN",
        "customer": make_customer("C-501"),
        "account_id": "A-501",
        "amount": 15000,
        "source_country": "UAE",
    })
    assert st == 200 and b3["decision"] == "APPROVE" and b3["balance_after"] == 35000, f"Money-in on frozen failed: {b3}"

    # seq=4: BILL_PAY out of FROZEN account -> DECLINE ACCOUNT_FROZEN
    st, b4 = post_decide({
        "session_id": sid,
        "seq": 4,
        "ts": "2026-12-10T22:07:00+06:00",
        "received_at": "2026-12-10T22:07:00+06:00",
        "type": "BILL_PAY",
        "customer": make_customer("C-501"),
        "account_id": "A-501",
        "amount": 500,
        "biller_category": "ELECTRICITY",
    })
    assert st == 200 and b4["decision"] == "DECLINE" and b4["reason_codes"] == ["ACCOUNT_FROZEN"], f"Frozen block failed: {b4}"
    print("  -> PASSED!")


# ---------------------------------------------------------
# TEST 6: Type Strictness, `not` over Missing, Unicode NFC & Inclusive Window
# ---------------------------------------------------------
def test_6_type_strictness_nfc_and_windows():
    print("\n[TEST 6] Type Strictness, Missing `not`, Unicode NFC & Inclusive vs Exclusive Windows...")
    sid = "HARD-S6"
    post_decide({
        "session_id": sid,
        "seq": 1,
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-601", "customer_id": "C-601", "balance": 100000}],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-TYPE",
                        "priority": 5,
                        "enabled": True,
                        "text": "If whether the payee is new is equal to the number 1, decline it as mule activity, and don't check any further rules.",
                    },
                    {
                        "id": "R-NFC",
                        "priority": 10,
                        "enabled": True,
                        "text": 'If it is not the case that the merchant\'s category is not equal to "GROCERY", and the memo contains any of these, ignoring case: "বিকাশ", "urgent", then hold it for the analysts as a social engineering scam, and keep checking the rest.',
                    },
                    {
                        "id": "R-WIN",
                        "priority": 15,
                        "enabled": True,
                        "text": "If the sum of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one including this event is 25000 Taka or more, and the sum of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one is less than 25000 Taka, decline it as mule activity, and don't check any further rules.",
                    },
                ],
            },
        },
    })

    # seq=2 at 22:00:00: 15,000 Taka with NFD Bangla memo
    nfd_memo = unicodedata.normalize("NFD", "Urgent বিকাশ cash")
    st, b2 = post_decide(make_transfer(sid, 2, "2026-12-10T22:00:00+06:00", "A-601", 15000, first_seen=None, memo=nfd_memo))
    assert st == 200 and b2["decision"] == "HOLD", f"seq=2 failed: {b2}"
    assert b2["matched_rules"] == ["R-NFC"], f"Type strictness or NFC/not-missing failed: {b2['matched_rules']}"

    # seq=3 at EXACT 22:30:00 (30m boundary included!): 10,000 Taka -> f.out_sum_30m=15000 (<25000), f.out_sum_30m_inc=25000 (>=25000) -> DECLINE!
    st, b3 = post_decide(make_transfer(sid, 3, "2026-12-10T22:30:00+06:00", "A-601", 10000, first_seen="2026-01-01", memo="normal"))
    assert st == 200 and b3["decision"] == "DECLINE" and b3["matched_rules"] == ["R-WIN"], f"Window inclusive/exclusive boundary failed: {b3}"
    assert b3["facts"].get("f.out_sum_30m") == 15000 and b3["facts"].get("f.out_sum_30m_inc") == 25000
    print("  -> PASSED!")


# ---------------------------------------------------------
# TEST 7: Concurrency Race Condition & Session Isolation
# ---------------------------------------------------------
def test_7_concurrency_and_isolation():
    print("\n[TEST 7] Rush Hour Concurrency (10 Simultaneous Transfers) & Isolation...")
    sid_a = "HARD-S7-A"
    sid_b = "HARD-S7-B"
    for sid in (sid_a, sid_b):
        post_decide({
            "session_id": sid,
            "seq": 1,
            "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "type": "SESSION_START",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 1500,
                "accounts": [{"account_id": "A-701", "customer_id": "C-701", "balance": 50000}],
                "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
            },
        })

    # Fire 10 sequential events concurrently for sid_a (each 10,000 against 50,000 balance)
    events = [
        make_transfer(sid_a, seq, f"2026-12-10T22:01:{seq:02d}+06:00", "A-701", 10000)
        for seq in range(2, 12)
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        results = list(ex.map(post_decide, events))

    approves = [b for st, b in results if st == 200 and b["decision"] == "APPROVE"]
    declines = [b for st, b in results if st == 200 and b["decision"] == "DECLINE" and b["reason_codes"] == ["INSUFFICIENT_FUNDS"]]
    assert len(approves) == 5 and len(declines) == 5, f"Concurrency bug! Approves={len(approves)}, Declines={len(declines)}"

    # Check isolation: sid_b with same account A-701 must still have full 50,000 balance!
    st_b, body_b = post_decide(make_transfer(sid_b, 2, "2026-12-10T22:05:00+06:00", "A-701", 50000))
    assert st_b == 200 and body_b["decision"] == "APPROVE" and body_b["balance_after"] == 0, f"Isolation broken: {body_b}"
    print("  -> PASSED!")


if __name__ == "__main__":
    test_1_ooo_and_stale_seq()
    test_2_idempotency_and_mismatch()
    test_3_validation_does_not_consume_seq()
    test_4_hold_capacity_internal_and_verdict()
    test_5_rule_ordering_freeze_and_money_in()
    test_6_type_strictness_nfc_and_windows()
    test_7_concurrency_and_isolation()
    print("\nALL 7 HARD TEST SUITES PASSED SUCCESSFULLY!")
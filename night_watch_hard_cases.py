"""Replay new Night Watch spec cases against a localhost service.

Put this file beside the project's night_watch_regression.py.
"""
import argparse
import json

from night_watch_regression import (
    card, case, decision, login, money, rule, ruleset, run,
    send, show, start, transfer, update,
)


def bill(seq, amount, seconds=None, account=1, **fields):
    return money(seq, "BILL_PAY", amount, seconds, account,
                 biller_category="ELECTRICITY", **fields)


def cashout(seq, amount, seconds=None, *, memo):
    return money(seq, "MFS_CASHOUT", amount, seconds, geo="Dhaka",
                 agent_id="AG-001", memo=memo)


def spec_cases():
    nested = rule(
        "either the amount is equal to 100 Taka or both the amount is equal "
        "to 200 Taka and the available balance is equal to 1000 Taka",
        "decline it with no fraud reason",
    )
    outcome_first = {
        **rule("the amount equals 150 Taka"),
        "text": "Decline it with no fraud reason when the amount is equal "
                "to 150 Taka, and keep checking the rest.",
    }
    inequality = rule("the amount is something other than 100 Taka", "decline it with no fraud reason")
    entry_modes = rule(
        "the card payment's entry mode is one of these: online or point of sale",
        "decline it with no fraud reason",
    )
    customer_total = rule(
        "the sum of amounts of earlier transfers or logins by the same "
        "customer in the 60 minutes before this event is equal to 125 Taka",
        "decline it with no fraud reason",
    )
    new_payee_total = rule(
        "the sum of amounts of earlier transfers from the same account to new "
        "payees in the 90 minutes before this event is equal to 200 Taka",
        "decline it with no fraud reason",
    )
    unknown_filter = rule(
        "the number of earlier online card payments at the same merchant in "
        "the 10 minutes before this event is missing or null",
        "decline it with no fraud reason",
    )
    usual_city = rule('the customer\'s home city is equal to "Dhaka"', "decline it with no fraud reason")
    old_payee = rule(
        "whether this is a transfer to a payee the customer has never paid "
        "before is equal to false",
        "decline it with no fraud reason",
    )
    home_transaction = rule("the payment was made in the customer's home city",
                            "decline it with no fraud reason")
    outgoing_including_current = rule(
        "the sum of amounts of outgoing payments (transfers, MFS cash-outs, "
        "card payments or bill payments) from the same account in the "
        "30 minutes before this event counting the current payment too "
        "is equal to 100 Taka",
        "decline it with no fraud reason",
    )
    customer_average = rule(
        "the customer's average monthly outgoing amount in Taka is equal to 20000",
        "decline it with no fraud reason",
    )
    known_payee_transfer = transfer(3, 80, payee="X-002")
    known_payee_transfer["counterparty"]["first_seen"] = "2026-12-09"
    pos_payment = {**card(3, 110), "entry_mode": "POS"}
    known_payee_history = transfer(3, 300, 181, payee="X-002")
    known_payee_history["counterparty"]["first_seen"] = "2026-12-09"
    return [
        case("R01", "An either branch can contain both conditions",
             send("start A-001 with 900 and A-002 with 1000", start(900, 1000, rules=ruleset(nested))),
             send("first OR branch true even though balance is 900", bill(2, 100),
                  decision("DECLINE", 900, matches=("R-1",), facts={"account.balance": 900})),
             send("first branch false and second branch balance false", bill(3, 200),
                  decision("APPROVE", 700, facts={"account.balance": 900})),
             send("both conditions in the second branch are true", bill(4, 200, account=2),
                  decision("DECLINE", 1000, matches=("R-1",), facts={"account.balance": 1000}))),
        case("R02", "Outcome-first rule with its continuation instruction at the end",
             send("start with outcome-first text", start(1000, rules=ruleset(outcome_first))),
             send("one Taka below equality", bill(2, 149), decision("APPROVE", 851)),
             send("equality should decline", bill(3, 150), decision("DECLINE", 851, matches=("R-1",)))),
        case("R03", "Numeric something other than preserves typed inequality",
             send("start with numeric inequality", start(1000, rules=ruleset(inequality))),
             send("equal amount falls through", bill(2, 100), decision("APPROVE", 900)),
             send("unequal amount matches", bill(3, 101), decision("DECLINE", 900, matches=("R-1",)))),
        case("R04", "Plain English entry modes are recognized in a list",
             send("start with both entry modes listed as words", start(1000, rules=ruleset(entry_modes))),
             send("online card payment", card(2, 100), decision("DECLINE", 1000, matches=("R-1",))),
             send("point-of-sale card payment", pos_payment, decision("DECLINE", 1000, matches=("R-1",)))),
        case("R05", "Customer amount sum spans rule updates and includes the window edge",
             send("start without rules", start(1000)),
             send("transfer one second outside the window", transfer(2, 300, 119), decision("APPROVE", 700)),
             send("transfer exactly 60 minutes before probe", transfer(3, 125, 120), decision("APPROVE", 575)),
             send("successful login has no amount", login(4, 3660, success=True)),
             send("install customer amount sum rule", update(5, ruleset(customer_total, version="V-2"), 3670)),
             send("bill payment reads historical sum 125", bill(6, 50, 3720),
                  decision("DECLINE", 575, matches=("R-1",), facts={"f.cust_amt_60m": 125}))),
        case("R06", "New-payee history sum differs from whether the current payee is new",
             send("start without rules", start(1000)),
             send("new-payee transfer at the 90-minute boundary", transfer(2, 200, 180),
                  decision("APPROVE", 800)),
             send("earlier transfer to a known payee", known_payee_history, decision("APPROVE", 500)),
             send("install rule over earlier new-payee transfers", update(4, ruleset(new_payee_total, version="V-2"), 5579)),
             send("bill payment reads historical new-payee sum", bill(5, 50, 5580),
                  decision("DECLINE", 500, matches=("R-1",), facts={"f.out_new_sum_90m": 200}))),
        case("R07", "A card feature with an unpublished key and filter is missing",
             send("start without rules", start(1000)),
             send("earlier online payment at the same merchant", card(2, 100), decision("APPROVE", 900)),
             send("install undefined merchant-scoped feature", update(3, ruleset(unknown_filter, version="V-2"))),
             send("missing test is true and no graded fact is echoed", card(4, 50),
                  decision("DECLINE", 900, matches=("R-1",)))),
        case("R08", "Customer home city is a string distinct from the location comparison",
             send("start with home-city rule", start(1000, rules=ruleset(usual_city))),
             send("bill payment has customer home city but no transaction city", bill(2, 100),
                  decision("DECLINE", 1000, matches=("R-1",)))),
        case("R09", "Explicit false on the previously unpaid payee predicate",
             send("start with the Boolean false rule", start(1000, rules=ruleset(old_payee))),
             send("payee without a first-paid date", transfer(2, 100),
                  decision("APPROVE", 900, facts={"counterparty.is_new": True})),
             send("payee with a first-paid date", known_payee_transfer,
                  decision("DECLINE", 900, matches=("R-1",), facts={"counterparty.is_new": False}))),
        case("R10", "An extra geo key on a bill payment cannot populate a built-in fact",
             send("start with the transaction location rule", start(1000, rules=ruleset(home_transaction))),
             send("bill payment with the documented fields", bill(2, 100),
                  decision("APPROVE", 900, facts={"txn.geo_is_home": None})),
             send("bill payment with extra client geo metadata", bill(3, 100, geo="Dhaka"),
                  decision("APPROVE", 800, facts={"txn.geo_is_home": None})),
             send("a transfer has a documented geo", transfer(4, 100),
                  decision("DECLINE", 800, matches=("R-1",), facts={"txn.geo_is_home": True}))),
        case("R11", "An inclusive outgoing sum counts the current payment",
             send("start without rules", start(1000)),
             send("payment one second older than the inclusive window", bill(2, 20, 119),
                  decision("APPROVE", 980)),
             send("payment exactly at the lower edge", bill(3, 75, 120), decision("APPROVE", 905)),
             send("install the inclusive sum rule", update(4, ruleset(outgoing_including_current, version="V-2"), 1919)),
             send("75 at the edge plus current 25 is 100", bill(5, 25, 1920),
                  decision("DECLINE", 905, matches=("R-1",), facts={"f.out_sum_30m_inc": 100}))),
        case("R12", "Monthly average is distinct from the percentage of that average",
             send("start with rule on customer profile average", start(1000, rules=ruleset(customer_average))),
             send("profile average is 20000 while payment is 0 percent after flooring", bill(2, 50),
                  decision("DECLINE", 1000, matches=("R-1",)))),
    ]


def control_cases():
    memo_rule = rule(
        'the memo of the latest earlier transfer or MFS cash-out on the same account '
        'is equal to "Utilities"',
        "decline it with no fraud reason",
    )
    quote_text = 'the memo contains any of these, ignoring case: "Café"'
    hold_rule = rule("the amount is equal to 150 Taka")
    return [
        case("C01", "Inclusive card window counts a declined attempt after an update",
             send("start with no rules", start(1000)),
             send("make a payment that fails funds check at the lower edge", card(2, 1200, 120),
                  decision("DECLINE", 1000, reason="INSUFFICIENT_FUNDS")),
             send("install card count rule", update(3, ruleset(rule(
                 "the number of earlier card payments of the same card in the "
                 "10 minutes before this event is equal to 1",
                 "decline it with no fraud reason",
             ), version="V-2"), 719)),
             send("edge is inclusive and a declined attempt counts", card(4, 20, 720),
                  decision("DECLINE", 1000, matches=("R-1",), facts={"f.card_count_10m": 1})),
             send("a second later only the immediately previous attempt counts", card(5, 20, 721),
                  decision("DECLINE", 1000, matches=("R-1",), facts={"f.card_count_10m": 1}))),
        case("C02", "Latest transfer-or-cash-out memo and exact event memo stay separate",
             send("start without rules", start(1000)),
             send("older transfer memo", transfer(2, 50, memo="Groceries"), decision("APPROVE", 950)),
             send("newer cash-out memo", cashout(3, 25, memo="Utilities"), decision("APPROVE", 925)),
             send("install latest memo rule", update(4, ruleset(memo_rule, version="V-2"))),
             send("current transfer still sees the earlier cash-out memo", transfer(5, 25, memo="Rent"),
                  decision("DECLINE", 925, matches=("R-1",), facts={"f.last_out_memo": "Utilities"}))),
        case("C03", "A retry gets the original decision after a rule replacement",
             send("start with hold text", start(1000, rules=ruleset(hold_rule))),
             send("hold is recorded", bill(2, 150), decision("HOLD", 850, matches=("R-1",))),
             send("replace with default decline", update(3, ruleset(version="V-2", default="DECLINE"))),
             send("new sequence uses replacement", bill(4, 150), decision("DECLINE", 850)),
             send("old sequence replays the full old body", bill(2, 150),
                  decision("HOLD", 850, matches=("R-1",)), exact_replay="hold is recorded")),
        case("C04", "NFC and lowercase normalize only substring comparison",
             send("start with accent-bearing substring rule", start(1000, rules=ruleset(rule(quote_text)))),
             send("decomposed equivalent matches", transfer(2, 100, memo="CAFE\u0301"),
                  decision("HOLD", 900, matches=("R-1",))),
             send("missing accent is different", transfer(3, 100, memo="CAFE"),
                  decision("APPROVE", 800)),
             send("null is missing and cannot contain text", transfer(4, 100, memo=None),
                  decision("APPROVE", 700))),
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000, help="Localhost server port")
    parser.add_argument("--case", action="append", help="Case ID. Repeat to select several.")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--list", action="store_true", help="List cases")
    output.add_argument("--show", action="store_true", help="Print exact requests and expected JSON")
    output.add_argument("--json", action="store_true", help="Print actual responses and diffs as JSON")
    args = parser.parse_args()
    cases = {item["id"]: item for item in spec_cases() + control_cases()}
    selected = [value.upper() for value in args.case] if args.case else list(cases)
    if unknown := sorted(set(selected) - cases.keys()):
        parser.error("unknown case IDs: " + ", ".join(unknown))

    if args.list:
        for name in selected:
            print(name, cases[name]["title"])
        return 0
    if args.show:
        print(json.dumps([show(cases[name]) for name in selected], indent=2))
        return 0

    results = [run(cases[name], args.port) for name in selected]
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for result in results:
            verdict = "PASS" if result["passed"] else "FAIL"
            print(f"{verdict} {result['id']}  {result['title']}")
            for row in result["results"]:
                for field, (expected, observed) in row["differences"].items():
                    print(f"  {row['label']} / {field}: expected {expected!r}, got {observed!r}")
        print(f"\n{sum(entry['passed'] for entry in results)}/{len(results)} passed")
    return 0 if all(entry["passed"] for entry in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

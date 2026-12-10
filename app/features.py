import unicodedata
from datetime import datetime, date
from typing import Any, Optional
from app.constants import (
    DHAKA_TZ,
    MONEY_TYPES,
    MONEY_OUT_TYPES,
    BUILTIN_FACTS,
    ALL_FEATURES,
)
from app.validation import is_strict_int, is_strict_bool, is_strict_str


CUSTOMER_EVENT_TYPES = MONEY_TYPES | {"LOGIN", "SIM_SWAP", "DEVICE_CHANGE", "PASSWORD_RESET", "BENEFICIARY_ADD"}
CUSTOMER_FIELDS = {
    "customer.id", "customer.segment", "customer.age_band", "customer.account_age_days",
    "customer.last_active_days", "customer.avg_monthly_out", "customer.home_geo",
}
EVENT_SPECIFIC_FIELDS = {
    "TRANSFER": {
        "geo", "device_id", "rail", "memo", "counterparty.account_id",
        "counterparty.bank", "counterparty.name", "counterparty.first_seen",
    },
    "MFS_CASHOUT": {"geo", "memo", "agent_id"},
    "CARD_TXN": {"card_id", "merchant.id", "merchant.category", "merchant.country", "entry_mode"},
    "BILL_PAY": {"biller_category"},
    "SALARY_CREDIT": {"source"},
    "REMITTANCE_IN": {"source_country"},
    "LOGIN": {"device_id", "geo", "success"},
    "DEVICE_CHANGE": {"old_device_id", "new_device_id"},
    "PASSWORD_RESET": {"device_id", "method"},
    "BENEFICIARY_ADD": {"beneficiary.account_id", "beneficiary.bank", "beneficiary.name"},
    "ANALYST_VERDICT": {"ref_seq", "verdict"},
}


def parse_ts(ts_str: str) -> datetime:
    return datetime.fromisoformat(ts_str)


def get_nested_value(obj: Any, dotted_path: str) -> Any:
    """Resolve event.<path>. Returns None if missing, null, or traversing list/primitive."""
    parts = dotted_path.split(".")
    cur = obj
    for part in parts:
        if type(cur) is not dict or part not in cur:
            return None
        cur = cur[part]
    return cur


def _typed_key(val: Any) -> tuple:
    return (type(val), val)


def compute_fact_or_feature(
    name: str,
    event: dict,
    history: list[tuple[datetime, dict]],
    accounts: dict[str, dict],
    confirmed_fraud_payees: set[str],
) -> Any:
    etype = event["type"]
    cur_ts = parse_ts(event["ts"])
    cur_dhaka = cur_ts.astimezone(DHAKA_TZ)

    # 1. Event fields: event.<path>
    if name.startswith("event."):
        path = name[6:]
        if (
            path == "type"
            or path in EVENT_SPECIFIC_FIELDS.get(etype, ())
            or (etype in MONEY_TYPES and path in {"amount", "account_id"})
            or (etype in CUSTOMER_EVENT_TYPES and path in CUSTOMER_FIELDS)
        ):
            return get_nested_value(event, path)
        return None

    # 2. Built-in facts
    if name in BUILTIN_FACTS:
        if name == "account.balance":
            if etype not in MONEY_OUT_TYPES:
                return None
            acc_id = event.get("account_id")
            return accounts[acc_id]["balance"] if acc_id in accounts else None

        if name == "txn.hour":
            if etype not in MONEY_OUT_TYPES:
                return None
            return cur_dhaka.hour

        if name == "txn.geo_is_home":
            if etype not in MONEY_OUT_TYPES or "geo" not in EVENT_SPECIFIC_FIELDS.get(etype, ()):
                return None
            geo = event.get("geo")
            home_geo = get_nested_value(event, "customer.home_geo")
            if geo is None or home_geo is None:
                return None
            return geo == home_geo

        if name == "txn.amount_pct_of_monthly_avg":
            if etype not in MONEY_OUT_TYPES:
                return None
            amt = event["amount"]
            avg_out = get_nested_value(event, "customer.avg_monthly_out")
            if avg_out is None:
                return None
            return (amt * 100) // max(1, avg_out)

        if name == "counterparty.is_new":
            if etype != "TRANSFER":
                return None
            return get_nested_value(event, "counterparty.first_seen") is None

        if name == "counterparty.first_seen_days":
            if etype != "TRANSFER":
                return None
            fs = get_nested_value(event, "counterparty.first_seen")
            if fs is None:
                return None
            fs_date = date.fromisoformat(fs)
            return (cur_dhaka.date() - fs_date).days

        if name == "counterparty.confirmed_fraud":
            if etype != "TRANSFER":
                return None
            cp_id = get_nested_value(event, "counterparty.account_id")
            return cp_id in confirmed_fraud_payees

        if name == "counterparty.mins_since_beneficiary_add":
            if etype != "TRANSFER":
                return None
            cust_id = get_nested_value(event, "customer.id")
            cp_id = get_nested_value(event, "counterparty.account_id")
            if cust_id is None or cp_id is None:
                return None
            for past_ts, past_ev in reversed(history):
                if (
                    past_ev["type"] == "BENEFICIARY_ADD"
                    and get_nested_value(past_ev, "customer.id") == cust_id
                    and get_nested_value(past_ev, "beneficiary.account_id") == cp_id
                ):
                    return int((cur_ts - past_ts).total_seconds()) // 60
            return None

    # 3. Features: f.<name>
    if name not in ALL_FEATURES:
        return None

    cur_acc = event.get("account_id")
    cur_cust = get_nested_value(event, "customer.id")
    cur_card = event.get("card_id")
    cur_dev = event.get("device_id")
    cur_cp = get_nested_value(event, "counterparty.account_id")

    def in_window(past_ts: datetime, mins: int) -> bool:
        diff = (cur_ts - past_ts).total_seconds()
        return 0 <= diff <= mins * 60

    # --- Distinct count features ---
    if name == "f.agents_90m":
        if cur_acc is None:
            return None
        seen = set()
        for pts, pev in history:
            if pev["type"] == "MFS_CASHOUT" and pev.get("account_id") == cur_acc and in_window(pts, 90):
                ag = pev.get("agent_id")
                if ag is not None:
                    seen.add(_typed_key(ag))
        if etype == "MFS_CASHOUT" and event.get("agent_id") is not None:
            seen.add(_typed_key(event["agent_id"]))
        return len(seen)

    if name == "f.cp_senders_30m":
        if cur_cp is None:
            return None
        seen = set()
        for pts, pev in history:
            if (
                pev["type"] == "TRANSFER"
                and get_nested_value(pev, "counterparty.account_id") == cur_cp
                and in_window(pts, 30)
            ):
                acc = pev.get("account_id")
                if acc is not None:
                    seen.add(_typed_key(acc))
        if etype == "TRANSFER" and cur_acc is not None:
            seen.add(_typed_key(cur_acc))
        return len(seen)

    if name == "f.dev_people_60m":
        if cur_dev is None:
            return None
        seen = set()
        for pts, pev in history:
            if (
                pev["type"] in {"LOGIN", "TRANSFER"}
                and pev.get("device_id") == cur_dev
                and in_window(pts, 60)
            ):
                cid = get_nested_value(pev, "customer.id")
                if cid is not None:
                    seen.add(_typed_key(cid))
        return len(seen)

    if name == "f.devices_60m":
        if cur_cust is None:
            return None
        seen = set()
        for pts, pev in history:
            if (
                pev["type"] == "LOGIN"
                and get_nested_value(pev, "customer.id") == cur_cust
                and in_window(pts, 60)
            ):
                did = pev.get("device_id")
                if did is not None:
                    seen.add(_typed_key(did))
        return len(seen)

    if name == "f.payers_60m":
        if cur_cp is None:
            return None
        seen = set()
        for pts, pev in history:
            if (
                pev["type"] == "TRANSFER"
                and get_nested_value(pev, "counterparty.account_id") == cur_cp
                and in_window(pts, 60)
            ):
                acc = pev.get("account_id")
                if acc is not None:
                    seen.add(_typed_key(acc))
        return len(seen)

    if name == "f.senders_15m":
        if cur_cp is None:
            return None
        seen = set()
        for pts, pev in history:
            if (
                pev["type"] == "TRANSFER"
                and get_nested_value(pev, "counterparty.account_id") == cur_cp
                and in_window(pts, 15)
            ):
                acc = pev.get("account_id")
                if acc is not None:
                    seen.add(_typed_key(acc))
        if etype == "TRANSFER" and cur_acc is not None:
            seen.add(_typed_key(cur_acc))
        return len(seen)

    if name == "f.senders_to_cp_60m":
        if cur_cp is None:
            return None
        seen = set()
        for pts, pev in history:
            if (
                pev["type"] == "TRANSFER"
                and get_nested_value(pev, "counterparty.account_id") == cur_cp
                and in_window(pts, 60)
            ):
                acc = pev.get("account_id")
                if acc is not None:
                    seen.add(_typed_key(acc))
        if etype == "TRANSFER" and cur_acc is not None:
            seen.add(_typed_key(cur_acc))
        return len(seen)

    # --- Count features ---
    if name == "f.bills_20m":
        if cur_acc is None:
            return None
        return sum(
            1
            for pts, pev in history
            if pev["type"] == "BILL_PAY" and pev.get("account_id") == cur_acc and in_window(pts, 20)
        )

    if name in {"f.card_30m", "f.card_cnt_5m", "f.card_count_10m", "f.card_txn_15m"}:
        if cur_card is None:
            return None
        win = {"f.card_30m": 30, "f.card_cnt_5m": 5, "f.card_count_10m": 10, "f.card_txn_15m": 15}[name]
        return sum(
            1
            for pts, pev in history
            if pev["type"] == "CARD_TXN" and pev.get("card_id") == cur_card and in_window(pts, win)
        )

    if name == "f.small_card_10m":
        if cur_card is None:
            return None
        return sum(
            1
            for pts, pev in history
            if pev["type"] == "CARD_TXN"
            and pev.get("card_id") == cur_card
            and is_strict_int(pev.get("amount"))
            and pev["amount"] <= 100
            and in_window(pts, 10)
        )

    if name == "f.cash_count_60m":
        if cur_cust is None:
            return None
        return sum(
            1
            for pts, pev in history
            if pev["type"] == "MFS_CASHOUT"
            and get_nested_value(pev, "customer.id") == cur_cust
            and in_window(pts, 60)
        )

    if name == "f.cashouts_10m":
        if cur_acc is None:
            return None
        return sum(
            1
            for pts, pev in history
            if pev["type"] == "MFS_CASHOUT" and pev.get("account_id") == cur_acc and in_window(pts, 10)
        )

    if name == "f.dev_big_60m":
        if cur_dev is None:
            return None
        return sum(
            1
            for pts, pev in history
            if pev["type"] in {"TRANSFER", "MFS_CASHOUT"}
            and pev.get("device_id") == cur_dev
            and is_strict_int(pev.get("amount"))
            and pev["amount"] >= 10000
            and in_window(pts, 60)
        )

    if name == "f.dev_fail_30m":
        if cur_dev is None:
            return None
        return sum(
            1
            for pts, pev in history
            if pev["type"] == "LOGIN"
            and pev.get("device_id") == cur_dev
            and pev.get("success") is False
            and in_window(pts, 30)
        )

    if name == "f.failed_25m" or name.startswith("f.failed_logins_"):
        if cur_cust is None:
            return None
        win = 25 if name == "f.failed_25m" else int(name.split("_")[-1][:-1])
        return sum(
            1
            for pts, pev in history
            if pev["type"] == "LOGIN"
            and get_nested_value(pev, "customer.id") == cur_cust
            and pev.get("success") is False
            and in_window(pts, win)
        )

    if name == "f.out_cnt_60m" or name.startswith("f.out_count_"):
        if cur_acc is None:
            return None
        win = 60 if name == "f.out_cnt_60m" else int(name.split("_")[-1][:-1])
        return sum(
            1
            for pts, pev in history
            if pev["type"] in MONEY_OUT_TYPES and pev.get("account_id") == cur_acc and in_window(pts, win)
        )

    # --- Sum features ---
    if name == "f.cust_amt_60m":
        if cur_cust is None:
            return None
        return sum(
            pev["amount"]
            for pts, pev in history
            if pev["type"] in {"TRANSFER", "LOGIN"}
            and get_nested_value(pev, "customer.id") == cur_cust
            and is_strict_int(pev.get("amount"))
            and in_window(pts, 60)
        )

    if name == "f.out_new_sum_90m":
        if cur_acc is None:
            return None
        return sum(
            pev["amount"]
            for pts, pev in history
            if pev["type"] == "TRANSFER"
            and pev.get("account_id") == cur_acc
            and get_nested_value(pev, "counterparty.first_seen") is None
            and is_strict_int(pev.get("amount"))
            and in_window(pts, 90)
        )

    if name == "f.out_sum_30m_inc":
        if cur_acc is None:
            return None
        total = sum(
            pev["amount"]
            for pts, pev in history
            if pev["type"] in MONEY_OUT_TYPES
            and pev.get("account_id") == cur_acc
            and is_strict_int(pev.get("amount"))
            and in_window(pts, 30)
        )
        if etype in MONEY_OUT_TYPES and is_strict_int(event.get("amount")):
            total += event["amount"]
        return total

    if name.startswith("f.out_sum_"):
        if cur_acc is None:
            return None
        win = int(name.split("_")[-1][:-1])
        return sum(
            pev["amount"]
            for pts, pev in history
            if pev["type"] in MONEY_OUT_TYPES
            and pev.get("account_id") == cur_acc
            and is_strict_int(pev.get("amount"))
            and in_window(pts, win)
        )

    # --- Max features ---
    if name == "f.card_max_120m":
        if cur_card is None:
            return None
        vals = [
            pev["amount"]
            for pts, pev in history
            if pev["type"] == "CARD_TXN"
            and pev.get("card_id") == cur_card
            and is_strict_int(pev.get("amount"))
            and in_window(pts, 120)
        ]
        if etype == "CARD_TXN" and is_strict_int(event.get("amount")):
            vals.append(event["amount"])
        return max(vals) if vals else None

    if name == "f.card_max_30m":
        if cur_card is None:
            return None
        vals = [
            pev["amount"]
            for pts, pev in history
            if pev["type"] == "CARD_TXN"
            and pev.get("card_id") == cur_card
            and is_strict_int(pev.get("amount"))
            and in_window(pts, 30)
        ]
        return max(vals) if vals else None

    if name == "f.cash_max_45m":
        if cur_acc is None:
            return None
        vals = [
            pev["amount"]
            for pts, pev in history
            if pev["type"] == "MFS_CASHOUT"
            and pev.get("account_id") == cur_acc
            and is_strict_int(pev.get("amount"))
            and in_window(pts, 45)
        ]
        return max(vals) if vals else None

    if name == "f.tr_max_60m":
        if cur_acc is None:
            return None
        vals = [
            pev["amount"]
            for pts, pev in history
            if pev["type"] == "TRANSFER"
            and pev.get("account_id") == cur_acc
            and is_strict_int(pev.get("amount"))
            and in_window(pts, 60)
        ]
        return max(vals) if vals else None

    # --- Latest value features ---
    if name == "f.last_memo":
        if cur_acc is None:
            return None
        for _, pev in reversed(history):
            if pev["type"] == "TRANSFER" and pev.get("account_id") == cur_acc:
                return pev.get("memo")
        return None

    if name == "f.last_out_memo":
        if cur_acc is None:
            return None
        for _, pev in reversed(history):
            if pev["type"] in {"TRANSFER", "MFS_CASHOUT"} and pev.get("account_id") == cur_acc:
                return pev.get("memo")
        return None

    if name == "f.last_reset_method":
        if cur_cust is None:
            return None
        for _, pev in reversed(history):
            if pev["type"] == "PASSWORD_RESET" and get_nested_value(pev, "customer.id") == cur_cust:
                return pev.get("method")
        return None

    if name == "f.new_device":
        if cur_cust is None:
            return None
        for _, pev in reversed(history):
            if pev["type"] == "DEVICE_CHANGE" and get_nested_value(pev, "customer.id") == cur_cust:
                return pev.get("new_device_id")
        return None

    # --- Minutes-since features ---
    if name == "f.mins_since_device_change":
        if cur_cust is None:
            return None
        for pts, pev in reversed(history):
            if pev["type"] == "DEVICE_CHANGE" and get_nested_value(pev, "customer.id") == cur_cust:
                return int((cur_ts - pts).total_seconds()) // 60
        return None

    if name == "f.mins_since_fail":
        if cur_cust is None:
            return None
        for pts, pev in reversed(history):
            if (
                pev["type"] == "LOGIN"
                and get_nested_value(pev, "customer.id") == cur_cust
                and pev.get("success") is False
            ):
                return int((cur_ts - pts).total_seconds()) // 60
        return None

    if name == "f.mins_since_login":
        if cur_cust is None:
            return None
        for pts, pev in reversed(history):
            if (
                pev["type"] == "LOGIN"
                and get_nested_value(pev, "customer.id") == cur_cust
                and pev.get("success") is True
            ):
                return int((cur_ts - pts).total_seconds()) // 60
        return None

    if name == "f.mins_since_out":
        if cur_acc is None:
            return None
        for pts, pev in reversed(history):
            if pev["type"] in MONEY_OUT_TYPES and pev.get("account_id") == cur_acc:
                return int((cur_ts - pts).total_seconds()) // 60
        return None

    if name == "f.mins_since_reset":
        if cur_cust is None:
            return None
        for pts, pev in reversed(history):
            if pev["type"] == "PASSWORD_RESET" and get_nested_value(pev, "customer.id") == cur_cust:
                return int((cur_ts - pts).total_seconds()) // 60
        return None

    if name == "f.mins_since_sim_swap":
        if cur_cust is None:
            return None
        for pts, pev in reversed(history):
            if pev["type"] == "SIM_SWAP" and get_nested_value(pev, "customer.id") == cur_cust:
                return int((cur_ts - pts).total_seconds()) // 60
        return None

    return None


def eval_leaf(fact_val: Any, op: str, target_val: Any) -> bool:
    if op == "is_missing":
        return fact_val is None

    if fact_val is None:
        return False

    if op == "eq":
        return type(fact_val) is type(target_val) and fact_val == target_val

    if op == "neq":
        return type(fact_val) is type(target_val) and fact_val != target_val

    if op in {"gt", "gte", "lt", "lte"}:
        if not is_strict_int(fact_val) or not is_strict_int(target_val):
            return False
        if op == "gt":
            return fact_val > target_val
        if op == "gte":
            return fact_val >= target_val
        if op == "lt":
            return fact_val < target_val
        if op == "lte":
            return fact_val <= target_val

    if op in {"in", "not_in"}:
        if type(target_val) is not list:
            return False
        matched = any(type(fact_val) is type(item) and fact_val == item for item in target_val)
        return matched if op == "in" else not matched

    if op == "contains_any":
        if not is_strict_str(fact_val) or type(target_val) is not list:
            return False
        norm_fact = unicodedata.normalize("NFC", fact_val).lower()
        for item in target_val:
            if is_strict_str(item):
                norm_item = unicodedata.normalize("NFC", item).lower()
                if norm_item in norm_fact:
                    return True
        return False

    return False


def eval_condition(cond: dict, facts_cache: dict[str, Any]) -> bool:
    if "all" in cond:
        return all(eval_condition(c, facts_cache) for c in cond["all"])
    if "any" in cond:
        return any(eval_condition(c, facts_cache) for c in cond["any"])
    if "not" in cond:
        return not eval_condition(cond["not"], facts_cache)
    fact_name = cond["fact"]
    fact_val = facts_cache.get(fact_name, None)
    return eval_leaf(fact_val, cond["op"], cond["value"])

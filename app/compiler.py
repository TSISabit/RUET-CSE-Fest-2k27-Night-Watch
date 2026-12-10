import re
from typing import Any
from app.constants import (
    VALID_DECISIONS,
    VALID_REASONS,
    VALID_RAILS,
    BUILTIN_FACTS,
    ALL_FEATURES,
)


class CompilationError(Exception):
    pass


VALID_OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
QUOTED_VALUE = re.compile(r'"[^"]*"')
LOOKBACK_WINDOW = re.compile(
    r"\b(?:in|during)\s+(?:(?:the|last|past|previous|prior)\s+)*(\d+)\s+minutes\b(?!\s+ago\b)"
    r"|\b(\d+)\s+minutes\s+(?:before|preceding)\b"
)
SMALL_CARD_AMOUNT = re.compile(
    r"\b(?:amounts?\s+(?:(?:is|are|of|was|were)\s+)?"
    r"(?:(?:at most|no more than)\s+100(?:\s+taka)?|100(?:\s+taka)?\s+or less)"
    r"|(?:at most|no more than)\s+100\s+taka|100\s+taka\s+or less)\b",
    flags=re.IGNORECASE,
)
LARGE_DEVICE_AMOUNT = re.compile(
    r"\b(?:amounts?\s+(?:(?:is|are|of|was|were)\s+)?"
    r"(?:at least\s+10000(?:\s+taka)?|10000(?:\s+taka)?\s+or more)"
    r"|at least\s+10000\s+taka|10000\s+taka\s+or more)\b",
    flags=re.IGNORECASE,
)
ENTRY_MODE_VALUES = {
    "online": "ONLINE",
    "pos": "POS",
    "point of sale": "POS",
    "point-of-sale": "POS",
}
RAIL_VALUES = {rail.lower(): rail for rail in sorted(VALID_RAILS)}
RAIL_ALIAS = r"\b(?:" + "|".join(RAIL_VALUES) + r")\b"
DISTINCT = re.compile(r"\b(?:different|distinct)\b")
DISTINCT_DEVICE_VALUE = re.compile(
    r"\b(?:different|distinct)\s+(?:values of (?:the )?)?(?P<value>customers?|devices?)\b"
)
CURRENT_TRANSFER = r"(?:this|the current)\s+transfer"
TRANSFER_WINDOW_SCOPE = re.compile(
    rf"\b(?:(?P<excluded>(?:excluding|not\s+(?:including|counting))\s+{CURRENT_TRANSFER}"
    rf"|{CURRENT_TRANSFER}\s+(?:does not count|doesn't count|is excluded))"
    rf"|(?:including|counting)\s+{CURRENT_TRANSFER}"
    rf"|{CURRENT_TRANSFER}\s+(?:also counts|counts too|is included))\b"
)
INCLUDES_CURRENT_PAYMENT = re.compile(
    r"\b(?:(?<!not )(?:including|counting) (?:this|the current) (?:event|payment|transaction)"
    r"|(?:this|the current) (?:event|payment|transaction) (?:also counts|counts too|is included))\b"
)


def _mask_quoted_values(text: str) -> str:
    """Keep offsets the same so matches can be sliced from the original wording."""
    return QUOTED_VALUE.sub(lambda match: "\0" * len(match[0]), text)


def _split_unquoted(text: str, separator: str) -> list[str]:
    parts = []
    start = 0
    for match in re.finditer(separator, _mask_quoted_values(text), flags=re.IGNORECASE):
        parts.append(text[start:match.start()])
        start = match.end()
    parts.append(text[start:])
    return parts


def _lookback_minutes(wording: str) -> int | None:
    match = LOOKBACK_WINDOW.search(wording)
    return int(match[1] or match[2]) if match else None


def collect_referenced_facts(cond: dict, out: set[str]) -> None:
    if "all" in cond:
        for c in cond["all"]:
            collect_referenced_facts(c, out)
    elif "any" in cond:
        for c in cond["any"]:
            collect_referenced_facts(c, out)
    elif "not" in cond:
        collect_referenced_facts(cond["not"], out)
    elif "fact" in cond:
        f = cond["fact"]
        if f in BUILTIN_FACTS or f in ALL_FEATURES:
            out.add(f)


def validate_compiled_rule(rule_ast: dict) -> dict:
    if type(rule_ast) is not dict:
        raise CompilationError("Invalid rule AST")
    if "when" not in rule_ast or "then" not in rule_ast or "stop" not in rule_ast:
        raise CompilationError("Missing AST keys")
    then = rule_ast["then"]
    if then.get("decision") not in VALID_DECISIONS:
        raise CompilationError("Invalid decision")
    if then.get("reason") not in VALID_REASONS:
        raise CompilationError("Invalid reason")
    if type(rule_ast["stop"]) is not bool:
        raise CompilationError("Invalid stop flag")
    if "freeze" in then and type(then["freeze"]) is not bool:
        raise CompilationError("Invalid freeze flag")
    then.setdefault("freeze", False)
    _validate_cond(rule_ast["when"])
    return rule_ast


def _validate_cond(cond: dict) -> None:
    if type(cond) is not dict:
        raise CompilationError("Condition must be object")
    if "all" in cond:
        if type(cond["all"]) is not list:
            raise CompilationError("all must be list")
        for c in cond["all"]:
            _validate_cond(c)
    elif "any" in cond:
        if type(cond["any"]) is not list:
            raise CompilationError("any must be list")
        for c in cond["any"]:
            _validate_cond(c)
    elif "not" in cond:
        _validate_cond(cond["not"])
    elif "fact" in cond and "op" in cond:
        if type(cond["fact"]) is not str or cond["op"] not in VALID_OPS:
            raise CompilationError("Invalid leaf condition")
        cond.setdefault("value", None)
    else:
        raise CompilationError("Unknown condition node")


def _parse_outcome(text: str) -> tuple[dict, bool]:
    low = _mask_quoted_values(text).lower().replace("’", "'")
    if "decline it" in low or re.search(r"\bdecline\b", low):
        decision = "DECLINE"
    elif "hold it" in low or re.search(r"\bhold\b", low):
        decision = "HOLD"
    elif "approve it" in low or re.search(r"\bapprove\b", low):
        decision = "APPROVE"
    else:
        raise CompilationError("Cannot determine decision")

    reason = "NONE"
    if "account takeover" in low:
        reason = "ACCOUNT_TAKEOVER"
    elif "mule activity" in low:
        reason = "MULE_ACTIVITY"
    elif "social engineering scam" in low:
        reason = "SOCIAL_ENGINEERING_SCAM"
    elif "card testing" in low:
        reason = "CARD_TESTING"
    elif "dormant reactivation" in low:
        reason = "DORMANT_REACTIVATION"
    elif "no fraud reason" in low:
        reason = "NONE"

    freeze = ("freeze the account" in low) if decision == "DECLINE" else False

    if "don't check any further rules" in low or "do not check any further rules" in low:
        stop = True
    elif "keep checking the rest" in low:
        stop = False
    else:
        raise CompilationError("Cannot determine stop flag")

    return {"decision": decision, "reason": reason, "freeze": freeze}, stop


def _extract_condition_text(text: str) -> str:
    parts = [p.strip() for p in _split_unquoted(text.strip(), r"\.\s+") if p.strip()]
    cond_parts = []
    for p in parts:
        pl = p.lower()
        if (
            pl.startswith("once that matches")
            or pl.startswith("when that matches")
            or pl.startswith("if so,")
            or pl.startswith("if it matches")
            or pl.startswith("when it matches")
        ):
            continue
        cond_parts.append(p)
    joined = " ".join(cond_parts)
    wording = _mask_quoted_values(joined)

    m = re.match(
        r"^(?:if|when)\s+(.+?)(?:,\s*then\s+|,\s*)(?:approve|hold|decline)\s+it\b.*$",
        wording,
        flags=re.IGNORECASE,
    )
    if m:
        return joined[m.start(1):m.end(1)].strip()

    m = re.match(
        r"^(?:approve|hold|decline)\s+it\b.+?\b(?:when|if)\s+(.+?)$",
        wording,
        flags=re.IGNORECASE,
    )
    if m:
        condition = joined[m.start(1):m.end(1)].strip()
        suffix = re.search(
            r"(?:\s*,\s*|\s+)(?:and\s+)?"
            r"(?:keep checking the rest|(?:don['’]t|do not) check any further rules)\.?$",
            _mask_quoted_values(condition),
            flags=re.IGNORECASE,
        )
        return condition[:suffix.start()].rstrip(" ,") if suffix else condition

    return joined


def _parse_list_value(item: str, enum_values: dict[str, str] | None = None) -> Any:
    item = re.sub(r"^the (?:number|string|boolean)\s+", "", item.strip(), flags=re.IGNORECASE)
    if QUOTED_VALUE.fullmatch(item):
        return item[1:-1]
    number = re.fullmatch(r"(-?\d+)(?:\s+(?:taka|minutes|days|times))?", item, flags=re.IGNORECASE)
    if number:
        return int(number[1])
    low = item.lower()
    if enum_values and low in enum_values:
        return enum_values[low]
    return {"true": True, "false": False, "null": None}.get(low, item)


def _parse_operator_and_value(clause: str, enum_values: dict[str, str] | None = None) -> tuple[str, Any]:
    wording = _mask_quoted_values(clause)
    low = wording.lower()

    if "is missing or null" in low or "is missing" in low:
        return "is_missing", None

    m_ca = re.search(r"contains any of these(?:,\s*ignoring case)?:\s*", wording, flags=re.IGNORECASE)
    if m_ca:
        return "contains_any", [match[0][1:-1] for match in QUOTED_VALUE.finditer(clause, m_ca.end())]

    m_in = re.search(
        r"\b(is one of|is none of)(?:\s+these)?(?:\s*:\s*|\s+)", wording, flags=re.IGNORECASE
    )
    if m_in:
        op = "in" if m_in[1].lower() == "is one of" else "not_in"
        raw = clause[m_in.end():].strip().rstrip(".")
        if "empty list" in _mask_quoted_values(raw).lower():
            return op, []
        items = _split_unquoted(raw, r"\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+")
        return op, [_parse_list_value(item, enum_values) for item in items if item.strip()]

    m_gte = re.search(
        r"(?:at least|or more)\s+(-?\d+)|(-?\d+)\s+(?:taka\s+|minutes\s+(?:ago\s+)?|days\s+(?:ago\s+)?|times\s+)?or more",
        low,
    )
    if m_gte:
        val = int(m_gte.group(1) or m_gte.group(2))
        return "gte", val

    m_lte = re.search(
        r"(?:no more than|at most)\s+(-?\d+)|(-?\d+)\s+(?:taka\s+|minutes\s+(?:ago\s+)?|days\s+(?:ago\s+)?|times\s+)?or less",
        low,
    )
    if m_lte:
        val = int(m_lte.group(1) or m_lte.group(2))
        return "lte", val

    m_gt = re.search(r"(?:more than|greater than)\s+(-?\d+)", low)
    if m_gt:
        return "gt", int(m_gt.group(1))

    m_lt = re.search(r"less than\s+(-?\d+)", low)
    if m_lt:
        return "lt", int(m_lt.group(1))

    m_num_type = re.search(r"the number\s+(-?\d+)", low)
    is_neq = ("is not equal to" in low) or ("is something other than" in low) or ("is not " in low)
    op = "neq" if is_neq else "eq"

    if m_num_type:
        return op, int(m_num_type.group(1))
    m_quote = QUOTED_VALUE.search(clause)
    if m_quote:
        return op, m_quote[0][1:-1]

    if re.search(r"\btrue\b", low):
        return op, True
    if re.search(r"\bfalse\b", low):
        return op, False
    if re.search(r"\bnull\b", low):
        return op, None

    m_eq_num = re.search(r"\b(?:equals|equal to|is something other than|is)\s+(-?\d+)\b", low)
    if m_eq_num:
        return op, int(m_eq_num.group(1))

    if enum_values:
        for alias, value in enum_values.items():
            if re.search(rf"\b{re.escape(alias)}\b", low):
                return op, value

    return "eq", True


def _map_leaf_phrase(clause: str) -> dict:
    wording = _mask_quoted_values(clause)
    low = wording.lower().replace("’", "'").strip()
    sums_amounts = bool(re.search(r"\b(?:sum|total)\b", low)) and "total number" not in low

    if "all of an empty list of conditions" in low:
        return {"all": []}
    if "any of an empty list of conditions" in low or "one of an empty list of values" in low:
        return {"any": []}

    if low.startswith("it is not the case that "):
        inner = clause[len("it is not the case that ") :].strip()
        return {"not": _parse_condition_expr(inner)}

    # Explicit "event type" comparison
    if "event type" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.type", "op": op, "value": val}

    # Specific Features & Built-in Facts (must be checked BEFORE generic "it's a transfer")
    if "sim" in low and "swap" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.mins_since_sim_swap", "op": op, "value": val}

    new_payee = "never paid before" in low or ("payee" in low and "new" in low)
    if new_payee and "transfer" in low and sums_amounts:
        op, val = _parse_operator_and_value(clause)
        fact = "f.out_new_sum_90m" if _lookback_minutes(low) == 90 else "unknown.undefined_fact"
        return {"fact": fact, "op": op, "value": val}

    if new_payee:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "counterparty.is_new", "op": op, "value": val}

    if "confirmed" in low and "fraud" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "counterparty.confirmed_fraud", "op": op, "value": val}

    if "first paid" in low and "days" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "counterparty.first_seen_days", "op": op, "value": val}

    if "first paid" in low and ("date" in low or "missing" in low):
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.counterparty.first_seen", "op": op, "value": val}

    if "added" in low and "beneficiary" in low and "minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "counterparty.mins_since_beneficiary_add", "op": op, "value": val}

    if "outgoing payment" in low or (
        "transfers" in low and "mfs cash-outs" in low and "card payments" in low and "bill payments" in low
    ):
        op, val = _parse_operator_and_value(clause)
        window = _lookback_minutes(low)
        fact = "unknown.undefined_fact"
        if sums_amounts:
            if INCLUDES_CURRENT_PAYMENT.search(low):
                if window == 30:
                    fact = "f.out_sum_30m_inc"
            elif window in (15, 30, 60, 90):
                fact = f"f.out_sum_{window}m"
        elif window in (10, 15, 20, 25, 30):
            fact = f"f.out_count_{window}m"
        elif window == 60:
            fact = "f.out_cnt_60m"
        elif window is None and re.search(r"\b(?:since|last|latest)\b", low):
            fact = "f.mins_since_out"
        return {"fact": fact, "op": op, "value": val}

    if sums_amounts and all(word in low for word in ("amount", "transfer", "login", "customer")):
        op, val = _parse_operator_and_value(clause)
        fact = "f.cust_amt_60m" if _lookback_minutes(low) == 60 else "unknown.undefined_fact"
        return {"fact": fact, "op": op, "value": val}

    if "failed to log in" in low or ("failed login" in low):
        op, val = _parse_operator_and_value(clause)
        window = _lookback_minutes(low)
        fact = "unknown.undefined_fact"
        if window is None:
            if re.search(r"\b(?:since|last|latest)\b", low) or re.search(r"\bminutes ago\b", low):
                fact = "f.mins_since_fail"
        elif "device" in low:
            if window == 30:
                fact = "f.dev_fail_30m"
        elif window == 25:
            fact = "f.failed_25m"
        elif window in (20, 30, 45, 60):
            fact = f"f.failed_logins_{window}m"
        return {"fact": fact, "op": op, "value": val}

    distinct_device_value = DISTINCT_DEVICE_VALUE.search(low)
    if distinct_device_value and "device" in low and _lookback_minutes(low) == 60:
        op, val = _parse_operator_and_value(clause)
        value = distinct_device_value["value"]
        fact = "f.dev_people_60m" if value.startswith("customer") else "f.devices_60m"
        return {"fact": fact, "op": op, "value": val}

    if ("login" in low or "logged in" in low) and "minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.mins_since_login", "op": op, "value": val}

    if "password" in low and "reset" in low:
        op, val = _parse_operator_and_value(clause)
        if "method" in low:
            return {"fact": "f.last_reset_method", "op": op, "value": val}
        return {"fact": "f.mins_since_reset", "op": op, "value": val}

    if "device change" in low or "moved the account" in low:
        op, val = _parse_operator_and_value(clause)
        if "new device" in low:
            return {"fact": "f.new_device", "op": op, "value": val}
        return {"fact": "f.mins_since_device_change", "op": op, "value": val}

    if DISTINCT.search(low) and "agent" in low and _lookback_minutes(low) == 90:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.agents_90m", "op": op, "value": val}

    if "bill payment" in low and "20 minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.bills_20m", "op": op, "value": val}

    if "card payment" in low and (window := _lookback_minutes(low)) is not None:
        if re.search(r"\b(?:merchant|online|pos|point[- ]of[- ]sale|entry mode)\b", low):
            op, val = _parse_operator_and_value(clause)
            return {"fact": "unknown.undefined_fact", "op": op, "value": val}
        small_amount = SMALL_CARD_AMOUNT.search(wording)
        if small_amount:
            # This comparison filters historical payments. A separate comparison tests the count.
            count_clause = clause[:small_amount.start()] + clause[small_amount.end():]
            op, val = _parse_operator_and_value(count_clause)
            fact = "f.small_card_10m" if window == 10 else "unknown.undefined_fact"
            return {"fact": fact, "op": op, "value": val}
        op, val = _parse_operator_and_value(clause)
        if "largest" in low:
            fact = {30: "f.card_max_30m", 120: "f.card_max_120m"}.get(window)
        else:
            fact = {5: "f.card_cnt_5m", 10: "f.card_count_10m",
                    15: "f.card_txn_15m", 30: "f.card_30m"}.get(window)
        return {"fact": fact or "unknown.undefined_fact", "op": op, "value": val}

    if "device" in low and "transfer" in low and "mfs cash-out" in low and _lookback_minutes(low) == 60:
        amount_filter = LARGE_DEVICE_AMOUNT.search(wording)
        if amount_filter:
            # The amount filter selects historical events. The other comparison tests their count.
            count_clause = clause[:amount_filter.start()] + clause[amount_filter.end():]
            op, val = _parse_operator_and_value(count_clause)
            return {"fact": "f.dev_big_60m", "op": op, "value": val}

    if "mfs cash-out" in low:
        op, val = _parse_operator_and_value(clause)
        if "largest" in low and "45 minutes" in low:
            return {"fact": "f.cash_max_45m", "op": op, "value": val}
        if "customer" in low and "60 minutes" in low:
            return {"fact": "f.cash_count_60m", "op": op, "value": val}
        if "10 minutes" in low:
            return {"fact": "f.cashouts_10m", "op": op, "value": val}

    if DISTINCT.search(low) and ("sender" in low or "account" in low) and "payee" in low:
        op, val = _parse_operator_and_value(clause)
        window = _lookback_minutes(low)
        scope = TRANSFER_WINDOW_SCOPE.search(low)
        excludes_current = scope["excluded"] is not None if scope else (
            "does not count" in low or "earlier" in low
        )
        if window == 60:
            fact = "f.payers_60m" if excludes_current else "f.senders_to_cp_60m"
            return {"fact": fact, "op": op, "value": val}
        if window in (15, 30):
            fact = {15: "f.senders_15m", 30: "f.cp_senders_30m"}[window]
            if scope and excludes_current:
                fact = "unknown.undefined_fact"
            return {"fact": fact, "op": op, "value": val}

    if "largest" in low and "transfer" in low and "60 minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.tr_max_60m", "op": op, "value": val}

    if "memo" in low:
        op, val = _parse_operator_and_value(clause)
        if "latest" in low or "last" in low:
            if "cash-out" in low:
                return {"fact": "f.last_out_memo", "op": op, "value": val}
            return {"fact": "f.last_memo", "op": op, "value": val}
        return {"fact": "event.memo", "op": op, "value": val}

    if "percent" in low or "%" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "txn.amount_pct_of_monthly_avg", "op": op, "value": val}

    if "average monthly outgoing" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.customer.avg_monthly_out", "op": op, "value": val}

    if "hour" in low and "dhaka" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "txn.hour", "op": op, "value": val}

    if re.match(
        r"^(?:(?:the|this) )?customer's (?:home|usual) (?:city|district|place|geo)\b",
        low,
    ):
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.customer.home_geo", "op": op, "value": val}

    if "home" in low and ("city" in low or "district" in low or "place" in low or "geo" in low):
        op, val = _parse_operator_and_value(clause)
        return {"fact": "txn.geo_is_home", "op": op, "value": val}

    if "available balance" in low or "account balance" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "account.balance", "op": op, "value": val}

    if "amount" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.amount", "op": op, "value": val}

    # Generic event type phrases
    if re.search(r"\b(?:it|this)(?:'s| is) a transfer\b", low):
        return {"fact": "event.type", "op": "eq", "value": "TRANSFER"}
    if re.search(r"\b(?:it|this)(?:'s| is) an? mfs cash-out\b", low):
        return {"fact": "event.type", "op": "eq", "value": "MFS_CASHOUT"}
    if re.search(r"\b(?:it|this)(?:'s| is) a card payment\b", low):
        return {"fact": "event.type", "op": "eq", "value": "CARD_TXN"}
    if re.search(r"\b(?:it|this)(?:'s| is) a bill payment\b", low):
        return {"fact": "event.type", "op": "eq", "value": "BILL_PAY"}
    if re.search(r"\b(?:it|this)(?:'s| is) a salary credit\b", low):
        return {"fact": "event.type", "op": "eq", "value": "SALARY_CREDIT"}
    if re.search(r"\b(?:it|this)(?:'s| is) an incoming remittance\b", low):
        return {"fact": "event.type", "op": "eq", "value": "REMITTANCE_IN"}

    if "rail" in low or re.search(RAIL_ALIAS, low):
        op, val = _parse_operator_and_value(clause, RAIL_VALUES)
        return {"fact": "event.rail", "op": op, "value": val}

    if "segment" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.customer.segment", "op": op, "value": val}

    if "elderly" in low or "60+" in low or "aged 60 or more" in low:
        if "elderly" in low:
            return {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"}
        return {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}

    for seg in ("STUDENT", "SALARIED", "BUSINESS", "EXPAT_FAMILY", "GENERAL"):
        if seg.lower().replace("_", " ") in low or seg.lower() in low:
            return {"fact": "event.customer.segment", "op": "eq", "value": seg}

    if "age band" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.customer.age_band", "op": op, "value": val}

    for band in ("18-25", "26-35", "36-45", "46-59"):
        if band in low:
            return {"fact": "event.customer.age_band", "op": "eq", "value": band}

    if "entry mode" in low:
        op, val = _parse_operator_and_value(clause, ENTRY_MODE_VALUES)
        return {"fact": "event.entry_mode", "op": op, "value": val}
    if "online" in low:
        return {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}
    if "point of sale" in low or re.search(r"\bpos\b", low):
        return {"fact": "event.entry_mode", "op": "eq", "value": "POS"}

    if "account age" in low or "opened" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.customer.account_age_days", "op": op, "value": val}

    if "last active" in low or "inactive" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.customer.last_active_days", "op": op, "value": val}

    if "merchant" in low and "category" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.merchant.category", "op": op, "value": val}

    if "merchant" in low and "country" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.merchant.country", "op": op, "value": val}

    if "biller" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.biller_category", "op": op, "value": val}

    if "source country" in low or "remittance came from" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.source_country", "op": op, "value": val}

    if re.search(r"\b(?:payee|counterparty)(?:'s)? name\b|\bname of the (?:payee|counterparty)\b", low):
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.counterparty.name", "op": op, "value": val}

    if "payee's bank" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.counterparty.bank", "op": op, "value": val}

    op, val = _parse_operator_and_value(clause)
    return {"fact": "unknown.undefined_fact", "op": op, "value": val}


def _split_condition_group(expr: str, conjunction: str = "and", *, first_only: bool = False) -> list[str]:
    expr = re.sub(
        r"^(?:(?:three|four|five|two)\s+things(?:\s+come\s+together)?|all of these):\s*",
        "",
        expr.strip(),
        flags=re.IGNORECASE,
    )
    parts = []
    cur = []
    in_quotes = False
    paren_depth = 0
    nested_conjunctions = []
    in_list_literal = False

    tokens = re.split(r'(\s+|"|\(|\)|,|;)', expr)
    for i, tok in enumerate(tokens):
        if not tok:
            continue
        if tok == '"':
            in_quotes = not in_quotes
            cur.append(tok)
        elif not in_quotes:
            if tok == "(":
                paren_depth += 1
                cur.append(tok)
            elif tok == ")":
                paren_depth = max(0, paren_depth - 1)
                cur.append(tok)
            elif paren_depth == 0:
                low = tok.lower()
                if low not in {"either", "both", "and", "or", ",", ";"}:
                    cur.append(tok)
                    continue

                cur_str_low = "".join(cur).lower()
                if (
                    "contains any of these" in cur_str_low
                    or "is one of" in cur_str_low
                    or "is none of" in cur_str_low
                ):
                    in_list_literal = True

                rest = "".join(tokens[i + 1:]).lstrip()
                # Commas may set off the current-transfer qualifier inside one comparison.
                if tok == "," and (
                    TRANSFER_WINDOW_SCOPE.match(rest.lower().replace("’", "'"))
                    or (
                        TRANSFER_WINDOW_SCOPE.search(cur_str_low.replace("’", "'"))
                        and re.match(r"(?:is|equals|are)\b", rest, flags=re.IGNORECASE)
                    )
                ):
                    cur.append(tok)
                    continue
                if low == "or" and re.match(r"(?:more|less)\b(?!\s+than\b)", rest, flags=re.IGNORECASE):
                    # Numeric boundaries such as "60 minutes ago or less" stay in the leaf.
                    cur.append(tok)
                    continue
                if in_list_literal and low not in {"either", "both"}:
                    follows_list_value = re.match(
                        r'"|-?\d|true\b|false\b|null\b|(?:and|or)\s+|'
                        r'online\b|pos\b|point[- ]of[- ]sale\b|'
                        rf'{RAIL_ALIAS}|'
                        r'(?:the )?(?:number\s+-?\d|string\s+"|boolean\s+(?:true|false)\b)',
                        rest, flags=re.IGNORECASE,
                    )
                    if follows_list_value or (tok == "," and not rest.lower().startswith("the ")):
                        cur.append(tok)
                        continue
                starts_both_group = low == "both" and not re.match(
                    r"(?:of|ends)\b", rest, flags=re.IGNORECASE
                )
                if low == "either" or starts_both_group:
                    nested_conjunctions.append("or" if low == "either" else "and")
                    in_list_literal = False
                    cur.append(tok)
                elif nested_conjunctions and low == nested_conjunctions[-1]:
                    nested_conjunctions.pop()
                    cur.append(tok)
                elif not nested_conjunctions and (
                    low == conjunction or (not first_only and tok in {",", ";"})
                ):
                    if re.match(r"which is (?:always|never) true\b", rest, flags=re.IGNORECASE):
                        cur.append(tok)
                        continue
                    in_list_literal = False
                    piece = "".join(cur).strip().rstrip(",;")
                    if piece:
                        if first_only:
                            return [piece, rest]
                        parts.append(piece)
                    cur = []
                else:
                    cur.append(tok)
            else:
                cur.append(tok)
        else:
            cur.append(tok)

    last = "".join(cur).strip().rstrip(",")
    if last:
        parts.append(last)
    return parts


def _parse_condition_expr(expr: str) -> dict:
    expr = expr.strip().rstrip(".")
    low = expr.lower()

    empty_group = re.fullmatch(
        r"(all|any(?: one)?) of an empty list of conditions(?: (?:are|is) met)?"
        r"(?:,\s*which is (?:always|never) true)?",
        low,
    )
    if empty_group:
        return {"all" if empty_group[1] == "all" else "any": []}

    m_group_not = re.match(
        r"^it is not the case that\s+((?:both|either|all of these:|any one of these:).+)$",
        expr,
        flags=re.IGNORECASE,
    )
    if m_group_not:
        return {"not": _parse_condition_expr(m_group_not.group(1))}

    if low.startswith("any one of these:"):
        body = expr.split(":", 1)[1].strip()
        return {"any": [_parse_condition_expr(part) for part in _split_condition_group(body, "or")]}

    pair = re.match(r"^(?:on top of both of those\s+)?(either|both)\s+", low)
    if pair:
        group, conjunction = ("any", "or") if pair[1] == "either" else ("all", "and")
        parts = _split_condition_group(expr[pair.end():], conjunction, first_only=True)
        if len(parts) == 2:
            return {group: [_parse_condition_expr(part) for part in parts]}

    and_parts = _split_condition_group(expr)
    if len(and_parts) > 1:
        return {"all": [_parse_condition_expr(p) for p in and_parts]}

    if low.startswith("it is not the case that "):
        return {"not": _parse_condition_expr(expr[len("it is not the case that ") :])}

    cleaned = re.sub(r"^(?:on top of both of those|both)\s+", "", expr, flags=re.IGNORECASE).strip()
    return _map_leaf_phrase(cleaned)


def compile_rule_deterministic(rule_obj: dict) -> dict:
    text = rule_obj["text"]
    then_obj, stop_flag = _parse_outcome(text)
    cond_text = _extract_condition_text(text)
    when_ast = _parse_condition_expr(cond_text)
    compiled = {
        "id": rule_obj["id"],
        "priority": rule_obj["priority"],
        "enabled": rule_obj["enabled"],
        "when": when_ast,
        "then": then_obj,
        "stop": stop_flag,
    }
    return validate_compiled_rule(compiled)


async def compile_ruleset(ruleset_raw: dict) -> dict:
    compiled_rules = []

    for r in ruleset_raw.get("rules", []):
        if not r.get("enabled", False):
            compiled_rules.append(
                {
                    "id": r["id"],
                    "priority": r["priority"],
                    "enabled": False,
                    "when": {"all": []},
                    "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
                    "stop": False,
                }
            )
            continue

        compiled_rules.append(compile_rule_deterministic(r))

    compiled_rules.sort(key=lambda x: (x["priority"], x["id"]))

    referenced_facts: set[str] = set()
    for cr in compiled_rules:
        if cr["enabled"]:
            collect_referenced_facts(cr["when"], referenced_facts)

    return {
        "version": ruleset_raw.get("version", ""),
        "default": ruleset_raw.get("default", {"decision": "APPROVE", "reason": "NONE"}),
        "rules": compiled_rules,
        "referenced_facts": sorted(referenced_facts),
    }

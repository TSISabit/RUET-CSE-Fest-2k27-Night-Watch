import os
import re
import json
import httpx
from typing import Any
from app.constants import (
    VALID_DECISIONS,
    VALID_REASONS,
    BUILTIN_FACTS,
    ALL_FEATURES,
)


class CompilationError(Exception):
    pass


VALID_OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}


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
    low = text.lower()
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
    parts = [p.strip() for p in re.split(r"\.\s+", text.strip()) if p.strip()]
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

    m = re.match(
        r"^(?:if|when)\s+(.+?)(?:,\s*then\s+|,\s*)(?:approve|hold|decline)\s+it\b.*$",
        joined,
        flags=re.IGNORECASE,
    )
    if m:
        return m.group(1).strip()

    m = re.match(
        r"^(?:approve|hold|decline)\s+it\b.+?\b(?:when|if)\s+(.+?)$",
        joined,
        flags=re.IGNORECASE,
    )
    if m:
        return m.group(1).strip()

    return joined


def _parse_operator_and_value(clause: str) -> tuple[str, Any]:
    low = clause.lower()

    if "is missing or null" in low or "is missing" in low:
        return "is_missing", None

    m_ca = re.search(r"contains any of these(?:,\s*ignoring case)?:\s*(.+)$", clause, flags=re.IGNORECASE)
    if m_ca:
        raw = m_ca.group(1).strip().rstrip(".")
        if "empty list" in raw.lower():
            return "contains_any", []
        items = re.findall(r'"([^"]*)"', raw)
        return "contains_any", items

    m_in = re.search(r"\b(is one of|is none of)(?:\s+these)?:\s*(.+)$", clause, flags=re.IGNORECASE)
    if m_in:
        op = "in" if "one" in m_in.group(1).lower() else "not_in"
        raw = m_in.group(2).strip().rstrip(".")
        if "empty list" in raw.lower():
            return op, []
        if '"' in raw:
            return op, re.findall(r'"([^"]*)"', raw)
        nums = re.findall(r"-?\d+", raw)
        if nums:
            return op, [int(x) for x in nums]
        return op, [x.strip() for x in raw.split(",") if x.strip()]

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
    m_str_type = re.search(r'the string\s+"([^"]*)"', clause)

    is_neq = ("is not equal to" in low) or ("is something other than" in low) or ("is not " in low)
    op = "neq" if is_neq else "eq"

    if m_num_type:
        return op, int(m_num_type.group(1))
    if m_str_type:
        return op, m_str_type.group(1)

    m_quote = re.search(r'"([^"]*)"', clause)
    if m_quote:
        return op, m_quote.group(1)

    if re.search(r"\btrue\b", low):
        return op, True
    if re.search(r"\bfalse\b", low):
        return op, False

    m_eq_num = re.search(r"(?:equals|equal to|is)\s+(-?\d+)\b", low)
    if m_eq_num:
        return op, int(m_eq_num.group(1))

    return "eq", True


def _map_leaf_phrase(clause: str) -> dict:
    low = clause.lower().strip()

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

    if "never paid before" in low or ("payee" in low and "new" in low):
        op, val = _parse_operator_and_value(clause)
        if "never paid before" in low and "number" not in low and "string" not in low:
            return {"fact": "counterparty.is_new", "op": "eq", "value": True}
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
        if "sum" in low or "total" in low:
            if "including this" in low or "also counts" in low:
                return {"fact": "f.out_sum_30m_inc", "op": op, "value": val}
            for w in (15, 30, 60, 90):
                if f"{w} minutes" in low:
                    return {"fact": f"f.out_sum_{w}m", "op": op, "value": val}
        if "minutes" in low and ("since" in low or "last" in low or "latest" in low):
            return {"fact": "f.mins_since_out", "op": op, "value": val}
        for w in (10, 15, 20, 25, 30):
            if f"{w} minutes" in low:
                return {"fact": f"f.out_count_{w}m", "op": op, "value": val}
        if "60 minutes" in low:
            return {"fact": "f.out_cnt_60m", "op": op, "value": val}

    if "failed to log in" in low or ("failed login" in low):
        op, val = _parse_operator_and_value(clause)
        if "device" in low and "30 minutes" in low:
            return {"fact": "f.dev_fail_30m", "op": op, "value": val}
        if "25 minutes" in low:
            return {"fact": "f.failed_25m", "op": op, "value": val}
        for w in (20, 30, 45, 60):
            if f"{w} minutes" in low:
                return {"fact": f"f.failed_logins_{w}m", "op": op, "value": val}
        return {"fact": "f.mins_since_fail", "op": op, "value": val}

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

    if "different" in low and "agent" in low and "90 minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.agents_90m", "op": op, "value": val}

    if "bill payment" in low and "20 minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.bills_20m", "op": op, "value": val}

    if "card payment" in low:
        op, val = _parse_operator_and_value(clause)
        if "100" in low and "10 minutes" in low:
            return {"fact": "f.small_card_10m", "op": op, "value": val}
        if "largest" in low:
            if "120 minutes" in low:
                return {"fact": "f.card_max_120m", "op": op, "value": val}
            return {"fact": "f.card_max_30m", "op": op, "value": val}
        if "5 minutes" in low:
            return {"fact": "f.card_cnt_5m", "op": op, "value": val}
        if "10 minutes" in low:
            return {"fact": "f.card_count_10m", "op": op, "value": val}
        if "15 minutes" in low:
            return {"fact": "f.card_txn_15m", "op": op, "value": val}
        if "30 minutes" in low:
            return {"fact": "f.card_30m", "op": op, "value": val}

    if "mfs cash-out" in low:
        op, val = _parse_operator_and_value(clause)
        if "largest" in low and "45 minutes" in low:
            return {"fact": "f.cash_max_45m", "op": op, "value": val}
        if "customer" in low and "60 minutes" in low:
            return {"fact": "f.cash_count_60m", "op": op, "value": val}
        if "10 minutes" in low:
            return {"fact": "f.cashouts_10m", "op": op, "value": val}

    if "different" in low and ("sender" in low or "account" in low) and "payee" in low:
        op, val = _parse_operator_and_value(clause)
        if "15 minutes" in low:
            return {"fact": "f.senders_15m", "op": op, "value": val}
        if "30 minutes" in low:
            return {"fact": "f.cp_senders_30m", "op": op, "value": val}
        if "60 minutes" in low:
            if "does not count" in low or "earlier" in low:
                return {"fact": "f.payers_60m", "op": op, "value": val}
            return {"fact": "f.senders_to_cp_60m", "op": op, "value": val}

    if "different" in low and "customer" in low and "device" in low and "60 minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.dev_people_60m", "op": op, "value": val}

    if "different" in low and "device" in low and "60 minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.devices_60m", "op": op, "value": val}

    if "10000" in low and "device" in low and "60 minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.dev_big_60m", "op": op, "value": val}

    if "new payee" in low and "90 minutes" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "f.out_new_sum_90m", "op": op, "value": val}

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

    if "percent" in low or "monthly" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "txn.amount_pct_of_monthly_avg", "op": op, "value": val}

    if "hour" in low and "dhaka" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "txn.hour", "op": op, "value": val}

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
    if re.search(r"\bit(?:'s| is) a transfer\b", low):
        return {"fact": "event.type", "op": "eq", "value": "TRANSFER"}
    if re.search(r"\bit(?:'s| is) an? mfs cash-out\b", low):
        return {"fact": "event.type", "op": "eq", "value": "MFS_CASHOUT"}
    if re.search(r"\bit(?:'s| is) a card payment\b", low):
        return {"fact": "event.type", "op": "eq", "value": "CARD_TXN"}
    if re.search(r"\bit(?:'s| is) a bill payment\b", low):
        return {"fact": "event.type", "op": "eq", "value": "BILL_PAY"}
    if re.search(r"\bit(?:'s| is) a salary credit\b", low):
        return {"fact": "event.type", "op": "eq", "value": "SALARY_CREDIT"}
    if re.search(r"\bit(?:'s| is) an incoming remittance\b", low):
        return {"fact": "event.type", "op": "eq", "value": "REMITTANCE_IN"}

    if "rail" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.rail", "op": op, "value": val}
    for rail in ("NPSB", "BEFTN", "RTGS", "INTERNAL"):
        if rail.lower() in low:
            op, _ = _parse_operator_and_value(clause)
            return {"fact": "event.rail", "op": op if op in {"eq", "neq"} else "eq", "value": rail}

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
        op, val = _parse_operator_and_value(clause)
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

    if "payee's bank" in low:
        op, val = _parse_operator_and_value(clause)
        return {"fact": "event.counterparty.bank", "op": op, "value": val}

    op, val = _parse_operator_and_value(clause)
    return {"fact": "unknown.undefined_fact", "op": op, "value": val}


def _split_top_level_and(expr: str) -> list[str]:
    expr = re.sub(
        r"^(?:three|four|five|two)\s+things(?:\s+come\s+together)?:\s*|all of these:\s*",
        "",
        expr.strip(),
        flags=re.IGNORECASE,
    )
    parts = []
    cur = []
    in_quotes = False
    paren_depth = 0
    in_either = 0
    in_list_literal = False

    tokens = re.split(r'(\s+|"|\(|\)|,)', expr)
    for tok in tokens:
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
                cur_str_low = "".join(cur).lower()
                if (
                    "contains any of these" in cur_str_low
                    or "is one of" in cur_str_low
                    or "is none of" in cur_str_low
                ):
                    in_list_literal = True

                if low == "either":
                    in_either += 1
                    in_list_literal = False
                    cur.append(tok)
                elif low == "or" and in_either > 0:
                    in_either -= 1
                    cur.append(tok)
                elif low == "and" and in_either == 0:
                    in_list_literal = False
                    piece = "".join(cur).strip().rstrip(",")
                    if piece:
                        parts.append(piece)
                    cur = []
                elif tok == "," and in_either == 0 and not in_list_literal:
                    piece = "".join(cur).strip().rstrip(",")
                    if piece:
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

    m_group_not = re.match(
        r"^it is not the case that\s+((?:both|either|all of these:|any one of these:).+)$",
        expr,
        flags=re.IGNORECASE,
    )
    if m_group_not:
        return {"not": _parse_condition_expr(m_group_not.group(1))}

    and_parts = _split_top_level_and(expr)
    if len(and_parts) > 1:
        return {"all": [_parse_condition_expr(p) for p in and_parts]}

    if low.startswith("it is not the case that "):
        return {"not": _parse_condition_expr(expr[len("it is not the case that ") :])}

    if low.startswith("any one of these:"):
        body = expr.split(":", 1)[1].strip()
        subs = [s.strip() for s in re.split(r",\s*or\s+|;\s*|\s+or\s+", body) if s.strip()]
        return {"any": [_parse_condition_expr(s) for s in subs]}

    m_either = re.match(r"^(?:on top of both of those\s+)?either\s+(.+?)\s+or\s+(.+)$", expr, flags=re.IGNORECASE)
    if m_either:
        return {
            "any": [
                _parse_condition_expr(m_either.group(1)),
                _parse_condition_expr(m_either.group(2)),
            ]
        }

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


SYSTEM_PROMPT = """You are the Night Watch Rule Language compiler for Byte City Bank.
Convert each English fraud rule into a JSON object matching:
{
  "when": <condition>,
  "then": {"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE", "freeze": boolean},
  "stop": boolean
}
Condition nodes:
- {"fact": "<keyword>", "op": "eq"|"neq"|"gt"|"gte"|"lt"|"lte"|"in"|"not_in"|"contains_any"|"is_missing", "value": <val>}
- {"all": [<cond>, ...]}
- {"any": [<cond>, ...]}
- {"not": <cond>}

Allowed keywords ONLY:
- event.* (event.type, event.amount, event.account_id, event.customer.id, event.customer.segment, event.customer.age_band, event.customer.account_age_days, event.customer.last_active_days, event.customer.avg_monthly_out, event.customer.home_geo, event.geo, event.device_id, event.rail, event.memo, event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen, event.agent_id, event.card_id, event.merchant.id, event.merchant.category, event.merchant.country, event.entry_mode, event.biller_category, event.source, event.source_country, event.success, event.old_device_id, event.new_device_id, event.method, event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict)
- Built-in: account.balance, txn.hour, txn.geo_is_home, txn.amount_pct_of_monthly_avg, counterparty.is_new, counterparty.first_seen_days, counterparty.confirmed_fraud, counterparty.mins_since_beneficiary_add
- Features: f.agents_90m, f.bills_20m, f.card_30m, f.card_cnt_5m, f.card_count_10m, f.card_max_120m, f.card_max_30m, f.card_txn_15m, f.cash_count_60m, f.cash_max_45m, f.cashouts_10m, f.cp_senders_30m, f.cust_amt_60m, f.dev_big_60m, f.dev_fail_30m, f.dev_people_60m, f.devices_60m, f.failed_25m, f.failed_logins_20m, f.failed_logins_30m, f.failed_logins_45m, f.failed_logins_60m, f.last_memo, f.last_out_memo, f.last_reset_method, f.mins_since_device_change, f.mins_since_fail, f.mins_since_login, f.mins_since_out, f.mins_since_reset, f.mins_since_sim_swap, f.new_device, f.out_cnt_60m, f.out_count_10m, f.out_count_15m, f.out_count_20m, f.out_count_25m, f.out_count_30m, f.out_new_sum_90m, f.out_sum_30m_inc, f.out_sum_15m, f.out_sum_30m, f.out_sum_60m, f.out_sum_90m, f.payers_60m, f.senders_15m, f.senders_to_cp_60m, f.small_card_10m, f.tr_max_60m.
If a rule mentions anything not in this table, use "unknown.undefined_fact".
Return ONLY valid JSON."""


async def compile_ruleset(ruleset_raw: dict) -> dict:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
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

        compiled = None
        if api_key:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
                payload = {
                    "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                    "contents": [{"parts": [{"text": r["text"]}]}],
                    "generationConfig": {
                        "responseMimeType": "application/json",
                        "temperature": 0.0,
                        "thinkingConfig": {"thinkingBudget": 0},
                    },
                }
                async with httpx.AsyncClient(timeout=3.5) as client:
                    resp = await client.post(url, json=payload)
                    if resp.status_code == 200:
                        data = resp.json()
                        raw_txt = data["candidates"][0]["content"]["parts"][0]["text"]
                        parsed = json.loads(raw_txt)
                        parsed["id"] = r["id"]
                        parsed["priority"] = r["priority"]
                        parsed["enabled"] = True
                        compiled = validate_compiled_rule(parsed)
            except Exception:
                compiled = None

        if compiled is None:
            compiled = compile_rule_deterministic(r)

        compiled_rules.append(compiled)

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
import re
from datetime import datetime, date
from typing import Any, Optional, Tuple
from app.constants import (
    VALID_EVENT_TYPES,
    MONEY_TYPES,
    VALID_RAILS,
    VALID_ENTRY_MODES,
    VALID_VERDICTS,
    VALID_SEGMENTS,
    VALID_AGE_BANDS,
)

TS_REGEX = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+06:00")
DATE_REGEX = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def is_strict_int(val: Any) -> bool:
    return type(val) is int


def is_strict_bool(val: Any) -> bool:
    return type(val) is bool


def is_strict_str(val: Any) -> bool:
    return type(val) is str


def is_valid_ts(val: Any) -> bool:
    if not is_strict_str(val) or not TS_REGEX.fullmatch(val):
        return False
    try:
        datetime.fromisoformat(val)
        return True
    except ValueError:
        return False


def is_valid_date(val: Any) -> bool:
    if not is_strict_str(val) or not DATE_REGEX.match(val):
        return False
    try:
        date.fromisoformat(val)
        return True
    except ValueError:
        return False


def _require_fields(obj: dict, fields: list[str]) -> Optional[str]:
    for f in fields:
        if f not in obj or obj[f] is None:
            return "MISSING_FIELD"
    return None


def _validate_customer(cust: Any) -> Optional[str]:
    if type(cust) is not dict:
        return "INVALID_FIELD"
    req = [
        "id",
        "segment",
        "age_band",
        "account_age_days",
        "last_active_days",
        "avg_monthly_out",
        "home_geo",
    ]
    err = _require_fields(cust, req)
    if err:
        return err
    if not is_strict_str(cust["id"]) or not cust["id"]:
        return "INVALID_FIELD"
    if cust["segment"] not in VALID_SEGMENTS:
        return "INVALID_FIELD"
    if cust["age_band"] not in VALID_AGE_BANDS:
        return "INVALID_FIELD"
    if not is_strict_int(cust["account_age_days"]) or cust["account_age_days"] < 0:
        return "INVALID_FIELD"
    if not is_strict_int(cust["last_active_days"]) or cust["last_active_days"] < 0:
        return "INVALID_FIELD"
    if not is_strict_int(cust["avg_monthly_out"]) or cust["avg_monthly_out"] < 0:
        return "INVALID_FIELD"
    if not is_strict_str(cust["home_geo"]):
        return "INVALID_FIELD"
    return None


def validate_event_structure(event: dict) -> Optional[str]:
    # 1. Envelope check
    err = _require_fields(event, ["session_id", "seq", "type", "ts", "received_at"])
    if err:
        return err

    if not is_strict_str(event["session_id"]) or not event["session_id"]:
        return "INVALID_FIELD"
    if not is_strict_int(event["seq"]) or event["seq"] < 1:
        return "INVALID_FIELD"
    if not is_strict_str(event["type"]):
        return "INVALID_FIELD"
    if event["type"] not in VALID_EVENT_TYPES:
        return "UNKNOWN_TYPE"
    if not is_valid_ts(event["ts"]) or not is_valid_ts(event["received_at"]):
        return "INVALID_FIELD"
    # Both timestamps now have the same fixed-width format and offset.
    if event["received_at"] < event["ts"]:
        return "INVALID_FIELD"

    etype = event["type"]

    if etype == "SESSION_START":
        if event["seq"] != 1:
            return "INVALID_FIELD"
        err = _require_fields(event, ["config"])
        if err:
            return err
        cfg = event["config"]
        if type(cfg) is not dict:
            return "INVALID_FIELD"
        err = _require_fields(
            cfg,
            [
                "night_start",
                "night_end",
                "hold_capacity_per_hour",
                "gap_timeout_ms",
                "accounts",
                "rules",
            ],
        )
        if err:
            return err
        if not is_valid_ts(cfg["night_start"]) or not is_valid_ts(cfg["night_end"]):
            return "INVALID_FIELD"
        if not is_strict_int(cfg["hold_capacity_per_hour"]) or cfg["hold_capacity_per_hour"] < 0:
            return "INVALID_FIELD"
        if not is_strict_int(cfg["gap_timeout_ms"]) or cfg["gap_timeout_ms"] <= 0:
            return "INVALID_FIELD"
        if type(cfg["accounts"]) is not list or type(cfg["rules"]) is not dict:
            return "INVALID_FIELD"
        for acc in cfg["accounts"]:
            if type(acc) is not dict:
                return "INVALID_FIELD"
            err = _require_fields(acc, ["account_id", "customer_id", "balance"])
            if err:
                return err
            if (
                not is_strict_str(acc["account_id"])
                or not is_strict_str(acc["customer_id"])
                or not is_strict_int(acc["balance"])
                or acc["balance"] < 0
            ):
                return "INVALID_FIELD"
        return None

    if etype == "SESSION_END":
        return None

    if etype == "RULES_UPDATE":
        err = _require_fields(event, ["rules"])
        if err:
            return err
        if type(event["rules"]) is not dict:
            return "INVALID_FIELD"
        return None

    if etype == "ANALYST_VERDICT":
        err = _require_fields(event, ["ref_seq", "verdict"])
        if err:
            return err
        if not is_strict_int(event["ref_seq"]) or event["ref_seq"] < 1:
            return "INVALID_FIELD"
        if event["verdict"] not in VALID_VERDICTS:
            return "INVALID_FIELD"
        return None

    # All remaining events require customer
    err = _require_fields(event, ["customer"])
    if err:
        return err
    err = _validate_customer(event["customer"])
    if err:
        return err

    if etype == "SIM_SWAP":
        return None

    if etype == "LOGIN":
        err = _require_fields(event, ["device_id", "geo", "success"])
        if err:
            return err
        if not is_strict_str(event["device_id"]) or not is_strict_str(event["geo"]):
            return "INVALID_FIELD"
        if not is_strict_bool(event["success"]):
            return "INVALID_FIELD"
        return None

    if etype == "DEVICE_CHANGE":
        err = _require_fields(event, ["old_device_id", "new_device_id"])
        if err:
            return err
        if not is_strict_str(event["old_device_id"]) or not is_strict_str(event["new_device_id"]):
            return "INVALID_FIELD"
        return None

    if etype == "PASSWORD_RESET":
        err = _require_fields(event, ["device_id", "method"])
        if err:
            return err
        if not is_strict_str(event["device_id"]) or not is_strict_str(event["method"]):
            return "INVALID_FIELD"
        return None

    if etype == "BENEFICIARY_ADD":
        err = _require_fields(event, ["beneficiary"])
        if err:
            return err
        ben = event["beneficiary"]
        if type(ben) is not dict:
            return "INVALID_FIELD"
        err = _require_fields(ben, ["account_id", "bank", "name"])
        if err:
            return err
        if (
            not is_strict_str(ben["account_id"])
            or not is_strict_str(ben["bank"])
            or not is_strict_str(ben["name"])
        ):
            return "INVALID_FIELD"
        return None

    # Money events common checks
    if etype in MONEY_TYPES:
        err = _require_fields(event, ["account_id", "amount"])
        if err:
            return err
        if not is_strict_str(event["account_id"]) or not event["account_id"]:
            return "INVALID_FIELD"
        if not is_strict_int(event["amount"]) or event["amount"] <= 0:
            return "INVALID_FIELD"

    if etype == "SALARY_CREDIT":
        err = _require_fields(event, ["source"])
        if err:
            return err
        if not is_strict_str(event["source"]):
            return "INVALID_FIELD"
        return None

    if etype == "REMITTANCE_IN":
        err = _require_fields(event, ["source_country"])
        if err:
            return err
        if not is_strict_str(event["source_country"]):
            return "INVALID_FIELD"
        return None

    if etype == "BILL_PAY":
        err = _require_fields(event, ["biller_category"])
        if err:
            return err
        if not is_strict_str(event["biller_category"]):
            return "INVALID_FIELD"
        return None

    if etype == "CARD_TXN":
        err = _require_fields(event, ["card_id", "merchant", "entry_mode"])
        if err:
            return err
        if not is_strict_str(event["card_id"]):
            return "INVALID_FIELD"
        if event["entry_mode"] not in VALID_ENTRY_MODES:
            return "INVALID_FIELD"
        merch = event["merchant"]
        if type(merch) is not dict:
            return "INVALID_FIELD"
        err = _require_fields(merch, ["id", "category", "country"])
        if err:
            return err
        if (
            not is_strict_str(merch["id"])
            or not is_strict_str(merch["category"])
            or not is_strict_str(merch["country"])
        ):
            return "INVALID_FIELD"
        return None

    if etype == "MFS_CASHOUT":
        err = _require_fields(event, ["agent_id", "geo"])
        if err:
            return err
        if not is_strict_str(event["agent_id"]) or not is_strict_str(event["geo"]):
            return "INVALID_FIELD"
        if "memo" in event and event["memo"] is not None and not is_strict_str(event["memo"]):
            return "INVALID_FIELD"
        return None

    if etype == "TRANSFER":
        err = _require_fields(event, ["rail", "device_id", "geo", "counterparty"])
        if err:
            return err
        if event["rail"] not in VALID_RAILS:
            return "INVALID_FIELD"
        if not is_strict_str(event["device_id"]) or not is_strict_str(event["geo"]):
            return "INVALID_FIELD"
        if "memo" in event and event["memo"] is not None and not is_strict_str(event["memo"]):
            return "INVALID_FIELD"
        cp = event["counterparty"]
        if type(cp) is not dict:
            return "INVALID_FIELD"
        err = _require_fields(cp, ["account_id", "bank", "name"])
        if err:
            return err
        if "first_seen" not in cp:
            return "MISSING_FIELD"
        if cp["first_seen"] is not None and not is_valid_date(cp["first_seen"]):
            return "INVALID_FIELD"
        if (
            not is_strict_str(cp["account_id"])
            or not is_strict_str(cp["bank"])
            or not is_strict_str(cp["name"])
        ):
            return "INVALID_FIELD"
        return None

    return None

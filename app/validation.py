from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

EVENT_TYPES: frozenset[str] = frozenset(
    {
        "ANALYST_VERDICT",
        "BENEFICIARY_ADD",
        "BILL_PAY",
        "CARD_TXN",
        "DEVICE_CHANGE",
        "LOGIN",
        "MFS_CASHOUT",
        "PASSWORD_RESET",
        "REMITTANCE_IN",
        "RULES_UPDATE",
        "SALARY_CREDIT",
        "SESSION_END",
        "SESSION_START",
        "SIM_SWAP",
        "TRANSFER",
    }
)

MONEY_IN_TYPES: frozenset[str] = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_OUT_TYPES: frozenset[str] = frozenset(
    {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
)
MONEY_TYPES: frozenset[str] = MONEY_IN_TYPES | MONEY_OUT_TYPES

RAILS: frozenset[str] = frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"})
ENTRY_MODES: frozenset[str] = frozenset({"ONLINE", "POS"})
VERDICTS: frozenset[str] = frozenset({"FRAUD", "LEGIT"})
SEGMENTS: frozenset[str] = frozenset(
    {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
)
AGE_BANDS: frozenset[str] = frozenset({"18-25", "26-35", "36-45", "46-59", "60+"})

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ValidationError(Exception):
    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


def canonical_json(obj: dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _is_int(v: Any) -> bool:
    return type(v) is int


def _is_bool(v: Any) -> bool:
    return type(v) is bool


def _is_str(v: Any) -> bool:
    return type(v) is str


def _require(obj: dict[str, Any], key: str) -> Any:
    if key not in obj or obj[key] is None:
        raise ValidationError(400, "MISSING_FIELD")
    return obj[key]


def _require_str(obj: dict[str, Any], key: str, allow_empty: bool = False) -> str:
    v = _require(obj, key)
    if not _is_str(v):
        raise ValidationError(400, "INVALID_FIELD")
    if not allow_empty and v == "":
        raise ValidationError(400, "INVALID_FIELD")
    return v


def _require_int(obj: dict[str, Any], key: str, min_val: int | None = None) -> int:
    v = _require(obj, key)
    if not _is_int(v):
        raise ValidationError(400, "INVALID_FIELD")
    if min_val is not None and v < min_val:
        raise ValidationError(400, "INVALID_FIELD")
    return v


def _require_bool(obj: dict[str, Any], key: str) -> bool:
    v = _require(obj, key)
    if not _is_bool(v):
        raise ValidationError(400, "INVALID_FIELD")
    return v


def _require_enum(obj: dict[str, Any], key: str, allowed: frozenset[str]) -> str:
    v = _require(obj, key)
    if not _is_str(v) or v not in allowed:
        raise ValidationError(400, "INVALID_FIELD")
    return v


def _require_ts(obj: dict[str, Any], key: str) -> datetime:
    v = _require(obj, key)
    if not _is_str(v) or not _TS_RE.match(v):
        raise ValidationError(400, "INVALID_FIELD")
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        raise ValidationError(400, "INVALID_FIELD")


def _validate_date_str(v: Any) -> date:
    if not _is_str(v) or not _DATE_RE.match(v):
        raise ValidationError(400, "INVALID_FIELD")
    try:
        return date.fromisoformat(v)
    except ValueError:
        raise ValidationError(400, "INVALID_FIELD")


def _validate_optional_memo(obj: dict[str, Any]) -> None:
    if "memo" in obj and obj["memo"] is not None:
        if not _is_str(obj["memo"]):
            raise ValidationError(400, "INVALID_FIELD")


def _validate_customer(obj: dict[str, Any]) -> None:
    cust = _require(obj, "customer")
    if not isinstance(cust, dict):
        raise ValidationError(400, "INVALID_FIELD")
    _require_str(cust, "id")
    _require_enum(cust, "segment", SEGMENTS)
    _require_enum(cust, "age_band", AGE_BANDS)
    _require_int(cust, "account_age_days", min_val=0)
    _require_int(cust, "last_active_days", min_val=0)
    _require_int(cust, "avg_monthly_out", min_val=0)
    _require_str(cust, "home_geo")


def _validate_counterparty(obj: dict[str, Any]) -> None:
    cp = _require(obj, "counterparty")
    if not isinstance(cp, dict):
        raise ValidationError(400, "INVALID_FIELD")
    _require_str(cp, "account_id")
    _require_str(cp, "bank")
    _require_str(cp, "name", allow_empty=True)
    if "first_seen" not in cp:
        raise ValidationError(400, "MISSING_FIELD")
    if cp["first_seen"] is not None:
        _validate_date_str(cp["first_seen"])


def _validate_beneficiary(obj: dict[str, Any]) -> None:
    ben = _require(obj, "beneficiary")
    if not isinstance(ben, dict):
        raise ValidationError(400, "INVALID_FIELD")
    _require_str(ben, "account_id")
    _require_str(ben, "bank")
    _require_str(ben, "name", allow_empty=True)


def _validate_merchant(obj: dict[str, Any]) -> None:
    m = _require(obj, "merchant")
    if not isinstance(m, dict):
        raise ValidationError(400, "INVALID_FIELD")
    _require_str(m, "id")
    _require_str(m, "category")
    _require_str(m, "country")


def _validate_config(obj: dict[str, Any]) -> None:
    cfg = _require(obj, "config")
    if not isinstance(cfg, dict):
        raise ValidationError(400, "INVALID_FIELD")
    _require_ts(cfg, "night_start")
    _require_ts(cfg, "night_end")
    _require_int(cfg, "hold_capacity_per_hour", min_val=0)
    _require_int(cfg, "gap_timeout_ms", min_val=0)
    accounts = _require(cfg, "accounts")
    if not isinstance(accounts, list):
        raise ValidationError(400, "INVALID_FIELD")
    for acc in accounts:
        if not isinstance(acc, dict):
            raise ValidationError(400, "INVALID_FIELD")
        _require_str(acc, "account_id")
        _require_str(acc, "customer_id")
        _require_int(acc, "balance")
    rules = _require(cfg, "rules")
    if not isinstance(rules, dict):
        raise ValidationError(400, "INVALID_FIELD")


def parse_and_validate_event(raw_body: bytes) -> dict[str, Any]:
    """Parse raw HTTP body and validate all envelope and type-specific fields.

    Raises ValidationError(400, <CODE>) on any violation.
    """
    try:
        text = raw_body.decode("utf-8")
        payload = json.loads(text)
    except Exception:
        raise ValidationError(400, "MALFORMED_JSON")

    if not isinstance(payload, dict):
        raise ValidationError(400, "MALFORMED_JSON")

    # Envelope validation
    _require_str(payload, "session_id")
    _require_int(payload, "seq", min_val=1)
    ev_type = _require(payload, "type")
    if not _is_str(ev_type):
        raise ValidationError(400, "INVALID_FIELD")
    if ev_type not in EVENT_TYPES:
        raise ValidationError(400, "UNKNOWN_TYPE")
    _require_ts(payload, "ts")
    _require_ts(payload, "received_at")

    # Type-specific validation
    if ev_type == "SESSION_START":
        _validate_config(payload)
    elif ev_type == "SESSION_END":
        pass
    elif ev_type == "RULES_UPDATE":
        rules = _require(payload, "rules")
        if not isinstance(rules, dict):
            raise ValidationError(400, "INVALID_FIELD")
    elif ev_type == "ANALYST_VERDICT":
        _require_int(payload, "ref_seq", min_val=1)
        _require_enum(payload, "verdict", VERDICTS)
    elif ev_type == "BENEFICIARY_ADD":
        _validate_customer(payload)
        _validate_beneficiary(payload)
    elif ev_type == "BILL_PAY":
        _validate_customer(payload)
        _require_str(payload, "account_id")
        _require_int(payload, "amount", min_val=1)
        _require_str(payload, "biller_category")
    elif ev_type == "CARD_TXN":
        _validate_customer(payload)
        _require_str(payload, "account_id")
        _require_int(payload, "amount", min_val=1)
        _require_str(payload, "card_id")
        _validate_merchant(payload)
        _require_enum(payload, "entry_mode", ENTRY_MODES)
    elif ev_type == "DEVICE_CHANGE":
        _validate_customer(payload)
        _require_str(payload, "old_device_id")
        _require_str(payload, "new_device_id")
    elif ev_type == "LOGIN":
        _validate_customer(payload)
        _require_str(payload, "device_id")
        _require_str(payload, "geo")
        _require_bool(payload, "success")
    elif ev_type == "MFS_CASHOUT":
        _validate_customer(payload)
        _require_str(payload, "account_id")
        _require_int(payload, "amount", min_val=1)
        _require_str(payload, "agent_id")
        _require_str(payload, "geo")
        _validate_optional_memo(payload)
    elif ev_type == "PASSWORD_RESET":
        _validate_customer(payload)
        _require_str(payload, "device_id")
        _require_str(payload, "method")
    elif ev_type == "REMITTANCE_IN":
        _validate_customer(payload)
        _require_str(payload, "account_id")
        _require_int(payload, "amount", min_val=1)
        _require_str(payload, "source_country")
    elif ev_type == "SALARY_CREDIT":
        _validate_customer(payload)
        _require_str(payload, "account_id")
        _require_int(payload, "amount", min_val=1)
        _require_str(payload, "source")
    elif ev_type == "SIM_SWAP":
        _validate_customer(payload)
    elif ev_type == "TRANSFER":
        _validate_customer(payload)
        _require_str(payload, "account_id")
        _require_int(payload, "amount", min_val=1)
        _require_enum(payload, "rail", RAILS)
        _require_str(payload, "device_id")
        _require_str(payload, "geo")
        _validate_counterparty(payload)
        _validate_optional_memo(payload)

    return payload


def validate_session_accounts(
    payload: dict[str, Any], known_accounts: frozenset[str]
) -> None:
    """Validate account_id (and INTERNAL counterparty.account_id) against config.accounts."""
    ev_type = payload["type"]
    if ev_type in MONEY_TYPES:
        if payload["account_id"] not in known_accounts:
            raise ValidationError(400, "UNKNOWN_ACCOUNT")
        if ev_type == "TRANSFER" and payload["rail"] == "INTERNAL":
            if payload["counterparty"]["account_id"] not in known_accounts:
                raise ValidationError(400, "UNKNOWN_ACCOUNT")

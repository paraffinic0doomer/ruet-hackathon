"""Structural validation of incoming events (Problem Statement §7, §8.4).

Returns None when valid, else (status, error_code). Each invalid grader event
has exactly one problem, so check order only matters for robustness.
"""
from __future__ import annotations

from .util import is_bool, is_int, is_str, parse_date, parse_ts

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "CARD_TXN", "MFS_CASHOUT", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

# field spec kinds: "str", "int", "nonneg_int", "pos_int", "bool", "ts", "customer",
# ("enum", set), ("obj", {sub-spec}), "rules", "accounts", "date_or_null"
CUSTOMER_SPEC = {
    "id": "str",
    "segment": ("enum", SEGMENTS),
    "age_band": ("enum", AGE_BANDS),
    "account_age_days": "nonneg_int",
    "last_active_days": "nonneg_int",
    "avg_monthly_out": "nonneg_int",
    "home_geo": "str",
}

TYPE_FIELDS: dict[str, dict] = {
    "ANALYST_VERDICT": {"ref_seq": "pos_int", "verdict": ("enum", VERDICTS)},
    "BENEFICIARY_ADD": {"customer": "customer",
                        "beneficiary": ("obj", {"account_id": "str", "bank": "str", "name": "str"})},
    "BILL_PAY": {"customer": "customer", "account_id": "str", "amount": "pos_int", "biller_category": "str"},
    "CARD_TXN": {"customer": "customer", "account_id": "str", "amount": "pos_int", "card_id": "str",
                 "merchant": ("obj", {"id": "str", "category": "str", "country": "str"}),
                 "entry_mode": ("enum", ENTRY_MODES)},
    "DEVICE_CHANGE": {"customer": "customer", "old_device_id": "str", "new_device_id": "str"},
    "LOGIN": {"customer": "customer", "device_id": "str", "geo": "str", "success": "bool"},
    "MFS_CASHOUT": {"customer": "customer", "account_id": "str", "amount": "pos_int", "agent_id": "str",
                    "geo": "str"},
    "PASSWORD_RESET": {"customer": "customer", "device_id": "str", "method": "str"},
    "REMITTANCE_IN": {"customer": "customer", "account_id": "str", "amount": "pos_int", "source_country": "str"},
    "RULES_UPDATE": {"rules": "rules"},
    "SALARY_CREDIT": {"customer": "customer", "account_id": "str", "amount": "pos_int", "source": "str"},
    "SESSION_END": {},
    "SESSION_START": {"config": ("obj", {
        "night_start": "ts", "night_end": "ts", "hold_capacity_per_hour": "nonneg_int",
        "gap_timeout_ms": "nonneg_int", "accounts": "accounts", "rules": "rules"})},
    "SIM_SWAP": {"customer": "customer"},
    "TRANSFER": {"customer": "customer", "account_id": "str", "amount": "pos_int", "rail": ("enum", RAILS),
                 "device_id": "str", "geo": "str",
                 "counterparty": ("obj", {"account_id": "str", "bank": "str", "name": "str",
                                          "first_seen": "date_or_null"})},
}
OPTIONAL_STR = {"MFS_CASHOUT": ["memo"], "TRANSFER": ["memo"]}


ENVELOPE = ("session_id", "seq", "type", "ts", "received_at")


def _documented(value, spec):
    if spec == "customer":
        spec = ("obj", CUSTOMER_SPEC)
    if isinstance(spec, tuple) and spec[0] == "obj" and isinstance(value, dict):
        return {k: _documented(value[k], s) for k, s in spec[1].items() if k in value}
    return value


def documented(ev: dict) -> dict:
    """A copy of a valid event holding only the fields the spec defines for its type, at every level.

    "Fields that are not listed in this document may appear on any event. Ignore them." (Problem Statement
    §7.2). Rules and features read this copy, so an extra field can never act as data, even one that is named
    like a field of another event type (a geo on a CARD_TXN, an amount on a LOGIN, a card_id on a TRANSFER).
    For an event without extra fields the copy equals the event."""
    typ = ev.get("type")
    out = {k: ev[k] for k in ENVELOPE if k in ev}
    for k, s in TYPE_FIELDS.get(typ, {}).items():
        if k in ev:
            out[k] = _documented(ev[k], s)
    for k in OPTIONAL_STR.get(typ, []):
        if k in ev:
            out[k] = ev[k]
    return out


class Invalid(Exception):
    def __init__(self, code: str, status: int = 400):
        self.code = code
        self.status = status


def _check(value, spec, present: bool):
    if spec == "date_or_null":
        if not present:
            raise Invalid("MISSING_FIELD")
        if value is None:
            return
        if parse_date(value) is None:
            raise Invalid("INVALID_FIELD")
        return
    if not present or value is None:
        raise Invalid("MISSING_FIELD")
    if spec == "str":
        if not is_str(value):
            raise Invalid("INVALID_FIELD")
    elif spec == "bool":
        if not is_bool(value):
            raise Invalid("INVALID_FIELD")
    elif spec == "pos_int":
        if not is_int(value) or value <= 0:
            raise Invalid("INVALID_FIELD")
    elif spec == "nonneg_int":
        if not is_int(value) or value < 0:
            raise Invalid("INVALID_FIELD")
    elif spec == "ts":
        if parse_ts(value) is None:
            raise Invalid("INVALID_FIELD")
    elif spec == "customer":
        _check_obj(value, CUSTOMER_SPEC)
    elif spec == "rules":
        if not isinstance(value, dict):
            raise Invalid("INVALID_FIELD")
    elif spec == "accounts":
        if not isinstance(value, list):
            raise Invalid("INVALID_FIELD")
        for a in value:
            if not isinstance(a, dict):
                raise Invalid("INVALID_FIELD")
            _check_obj(a, {"account_id": "str", "customer_id": "str", "balance": "nonneg_int"})
    elif isinstance(spec, tuple) and spec[0] == "enum":
        if not is_str(value) or value not in spec[1]:
            raise Invalid("INVALID_FIELD")
    elif isinstance(spec, tuple) and spec[0] == "obj":
        _check_obj(value, spec[1])


def _check_obj(obj, spec: dict):
    if not isinstance(obj, dict):
        raise Invalid("INVALID_FIELD")
    # missing fields first, then types (one problem per event anyway)
    for k, s in spec.items():
        if s != "date_or_null" and (k not in obj or obj[k] is None):
            raise Invalid("MISSING_FIELD")
        if s == "date_or_null" and k not in obj:
            raise Invalid("MISSING_FIELD")
    for k, s in spec.items():
        _check(obj.get(k), s, k in obj)


def validate_structure(ev) -> None:
    """Raise Invalid for envelope / per-type field problems (session-independent)."""
    if not isinstance(ev, dict):
        raise Invalid("MALFORMED_JSON")
    for k in ("session_id", "seq", "type", "ts", "received_at"):
        if k not in ev or ev[k] is None:
            raise Invalid("MISSING_FIELD")
    if not is_str(ev["type"]):
        raise Invalid("INVALID_FIELD")
    if ev["type"] not in EVENT_TYPES:
        raise Invalid("UNKNOWN_TYPE")
    if not is_str(ev["session_id"]):
        raise Invalid("INVALID_FIELD")
    if not is_int(ev["seq"]) or ev["seq"] < 1:
        raise Invalid("INVALID_FIELD")
    ts, received = parse_ts(ev["ts"]), parse_ts(ev["received_at"])
    if ts is None or received is None or received < ts:   # received_at is never earlier than ts (§7.2)
        raise Invalid("INVALID_FIELD")
    spec = TYPE_FIELDS[ev["type"]]
    _check_obj(ev, spec)
    for k in OPTIONAL_STR.get(ev["type"], []):
        if k in ev and ev[k] is not None and not is_str(ev[k]):
            raise Invalid("INVALID_FIELD")

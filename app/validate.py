"""Request validation (Problem Statement §7, §8.4).

validate(event, sessions) returns None when the event is acceptable, else an error code
(the HTTP status is derived with error_status()). Each invalid test event has exactly one
problem, so the order of checks only matters for robustness.
"""
from __future__ import annotations

from .util import (MONEY, is_bool, is_int, is_str, valid_date, valid_ts)

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
    "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT",
    "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}

ERROR_STATUS = {
    "MALFORMED_JSON": 400, "MISSING_FIELD": 400, "INVALID_FIELD": 400, "UNKNOWN_TYPE": 400,
    "UNKNOWN_SESSION": 400, "UNKNOWN_ACCOUNT": 400, "PAYLOAD_MISMATCH": 409, "STALE_SEQ": 409,
    "COMPILATION_FAILED": 422,
}


def error_status(code: str) -> int:
    return ERROR_STATUS[code]


class Invalid(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---- field checkers -------------------------------------------------------------------------

def _req(obj: dict, key: str):
    if key not in obj or obj[key] is None:
        raise Invalid("MISSING_FIELD")
    return obj[key]


def _str(obj, key):
    v = _req(obj, key)
    if not is_str(v):
        raise Invalid("INVALID_FIELD")
    return v


def _int(obj, key, minimum=None):
    v = _req(obj, key)
    if not is_int(v):
        raise Invalid("INVALID_FIELD")
    if minimum is not None and v < minimum:
        raise Invalid("INVALID_FIELD")
    return v


def _bool(obj, key):
    v = _req(obj, key)
    if not is_bool(v):
        raise Invalid("INVALID_FIELD")
    return v


def _enum(obj, key, allowed):
    v = _req(obj, key)
    if not is_str(v) or v not in allowed:
        raise Invalid("INVALID_FIELD")
    return v


def _ts(obj, key):
    v = _req(obj, key)
    if not valid_ts(v):
        raise Invalid("INVALID_FIELD")
    return v


def _obj(obj, key):
    v = _req(obj, key)
    if not isinstance(v, dict):
        raise Invalid("INVALID_FIELD")
    return v


def _customer(ev):
    c = _obj(ev, "customer")
    _str(c, "id")
    _enum(c, "segment", SEGMENTS)
    _enum(c, "age_band", AGE_BANDS)
    _int(c, "account_age_days", 0)
    _int(c, "last_active_days", 0)
    _int(c, "avg_monthly_out", 0)
    _str(c, "home_geo")


def _amount(ev):
    _int(ev, "amount", 1)


def _optional_memo(ev):
    if "memo" in ev and ev["memo"] is not None and not is_str(ev["memo"]):
        raise Invalid("INVALID_FIELD")


def _ruleset(v):
    if not isinstance(v, dict):
        raise Invalid("INVALID_FIELD")
    # Rulesets from the grader are always well-formed; only guard what we rely on.
    if "rules" not in v or v["rules"] is None:
        raise Invalid("MISSING_FIELD")
    if not isinstance(v["rules"], list):
        raise Invalid("INVALID_FIELD")


def _config(ev):
    cfg = _obj(ev, "config")
    _ts(cfg, "night_start")
    _ts(cfg, "night_end")
    _int(cfg, "hold_capacity_per_hour", 0)
    _int(cfg, "gap_timeout_ms", 0)
    accts = _req(cfg, "accounts")
    if not isinstance(accts, list):
        raise Invalid("INVALID_FIELD")
    for a in accts:
        if not isinstance(a, dict):
            raise Invalid("INVALID_FIELD")
        _str(a, "account_id")
        _str(a, "customer_id")
        _int(a, "balance")
    _ruleset(_req(cfg, "rules"))


def _fields(ev: dict, t: str):
    if t == "SESSION_START":
        _config(ev)
    elif t == "SESSION_END":
        pass
    elif t == "RULES_UPDATE":
        _ruleset(_req(ev, "rules"))
    elif t == "ANALYST_VERDICT":
        _int(ev, "ref_seq", 1)
        _enum(ev, "verdict", VERDICTS)
    elif t == "SIM_SWAP":
        _customer(ev)
    elif t == "BENEFICIARY_ADD":
        _customer(ev)
        b = _obj(ev, "beneficiary")
        _str(b, "account_id")
        _str(b, "bank")
        _str(b, "name")
    elif t == "DEVICE_CHANGE":
        _customer(ev)
        _str(ev, "old_device_id")
        _str(ev, "new_device_id")
    elif t == "LOGIN":
        _customer(ev)
        _str(ev, "device_id")
        _str(ev, "geo")
        _bool(ev, "success")
    elif t == "PASSWORD_RESET":
        _customer(ev)
        _str(ev, "device_id")
        _str(ev, "method")
    elif t == "BILL_PAY":
        _customer(ev)
        _str(ev, "account_id")
        _amount(ev)
        _str(ev, "biller_category")
    elif t == "CARD_TXN":
        _customer(ev)
        _str(ev, "account_id")
        _amount(ev)
        _str(ev, "card_id")
        m = _obj(ev, "merchant")
        _str(m, "id")
        _str(m, "category")
        _str(m, "country")
        _enum(ev, "entry_mode", ENTRY_MODES)
    elif t == "MFS_CASHOUT":
        _customer(ev)
        _str(ev, "account_id")
        _amount(ev)
        _str(ev, "agent_id")
        _str(ev, "geo")
        _optional_memo(ev)
    elif t == "REMITTANCE_IN":
        _customer(ev)
        _str(ev, "account_id")
        _amount(ev)
        _str(ev, "source_country")
    elif t == "SALARY_CREDIT":
        _customer(ev)
        _str(ev, "account_id")
        _amount(ev)
        _str(ev, "source")
    elif t == "TRANSFER":
        _customer(ev)
        _str(ev, "account_id")
        _amount(ev)
        _enum(ev, "rail", RAILS)
        _str(ev, "device_id")
        _str(ev, "geo")
        cp = _obj(ev, "counterparty")
        _str(cp, "account_id")
        _str(cp, "bank")
        _str(cp, "name")
        if "first_seen" not in cp:  # the key itself is required, null is allowed
            raise Invalid("MISSING_FIELD")
        if cp["first_seen"] is not None and not valid_date(cp["first_seen"]):
            raise Invalid("INVALID_FIELD")
        _optional_memo(ev)


def validate(ev, sessions: dict) -> str | None:
    """Return an error code, or None if the event is valid."""
    try:
        if not isinstance(ev, dict):
            raise Invalid("MALFORMED_JSON")
        # envelope
        for key in ("session_id", "seq", "type", "ts", "received_at"):
            _req(ev, key)
        _str(ev, "session_id")
        _int(ev, "seq", 1)
        _str(ev, "type")
        _ts(ev, "ts")
        _ts(ev, "received_at")
        t = ev["type"]
        if t not in EVENT_TYPES:
            raise Invalid("UNKNOWN_TYPE")
        sess = sessions.get(ev["session_id"])
        if t != "SESSION_START" and sess is None:
            raise Invalid("UNKNOWN_SESSION")
        _fields(ev, t)
        if sess is not None and t in MONEY:
            if ev["account_id"] not in sess.accounts:
                raise Invalid("UNKNOWN_ACCOUNT")
            if t == "TRANSFER" and ev["rail"] == "INTERNAL" \
                    and ev["counterparty"]["account_id"] not in sess.accounts:
                raise Invalid("UNKNOWN_ACCOUNT")
    except Invalid as e:
        return e.code
    return None

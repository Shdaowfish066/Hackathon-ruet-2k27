"""Small shared helpers: strict JSON typing, timestamps, dotted paths."""
from __future__ import annotations

import json
import re
from datetime import date, datetime

TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\+06:00$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_EPOCH = datetime(1970, 1, 1)

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT


def is_int(x) -> bool:
    """JSON integer: Python int but never bool."""
    return type(x) is int


def is_str(x) -> bool:
    return type(x) is str


def is_bool(x) -> bool:
    return type(x) is bool


def json_type(x) -> str:
    if x is None:
        return "null"
    if type(x) is bool:
        return "bool"
    if type(x) is int:
        return "int"
    if type(x) is float:
        return "float"
    if type(x) is str:
        return "str"
    if isinstance(x, list):
        return "list"
    if isinstance(x, dict):
        return "dict"
    return "other"


def strict_eq(a, b) -> bool:
    """Equality where values of different JSON types never match (True != 1)."""
    ta, tb = json_type(a), json_type(b)
    if ta != tb:
        return False
    return a == b


def valid_ts(s) -> bool:
    if not is_str(s):
        return False
    m = TS_RE.match(s)
    if not m:
        return False
    try:
        datetime(*(int(g) for g in m.groups()))
    except ValueError:
        return False
    return True


def valid_date(s) -> bool:
    if not is_str(s):
        return False
    m = DATE_RE.match(s)
    if not m:
        return False
    try:
        date(*(int(g) for g in m.groups()))
    except ValueError:
        return False
    return True


def ts_epoch(s: str) -> int:
    """Seconds since an arbitrary epoch. All timestamps share +06:00, so differences are exact."""
    dt = datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
    return int((dt - _EPOCH).total_seconds())


def ts_date(s: str) -> date:
    return date(int(s[0:4]), int(s[5:7]), int(s[8:10]))


def ts_hour(s: str) -> int:
    return int(s[11:13])


def get_path(obj, path: str):
    """Dotted-path lookup. Returns None when absent (absent and null are both 'missing')."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

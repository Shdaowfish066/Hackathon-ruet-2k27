"""Built-in facts and features (Rule Language §1.5, §1.6 and the keyword table §2).

compute(keyword, ev, ctx) -> value or None (None means missing).
ctx must expose: history (list of HistItem in seq order, current event NOT included),
accounts (dict account_id -> Account), confirmed_fraud (set of payee account ids).
"""
from __future__ import annotations

from dataclasses import dataclass

from .util import MONEY_OUT, get_path, json_type, strict_eq, ts_date, ts_epoch, ts_hour


@dataclass
class HistItem:
    seq: int
    t: int          # epoch seconds of ts
    type: str
    ev: dict


OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

KEY_ACCOUNT = "account_id"
KEY_CUSTOMER = "customer.id"
KEY_CARD = "card_id"
KEY_DEVICE = "device_id"
KEY_PAYEE = "counterparty.account_id"


def _failed(ev):
    return ev.get("success") is False


def _succeeded(ev):
    return ev.get("success") is True


def _big(ev):
    a = ev.get("amount")
    return type(a) is int and a >= 10000


def _small(ev):
    a = ev.get("amount")
    return type(a) is int and a <= 100


def _first_seen_missing(ev):
    return get_path(ev, "counterparty.first_seen") is None


@dataclass(frozen=True)
class Feat:
    agg: str                    # count | sum | max | distinct | latest | mins_since
    types: tuple
    key: str
    window: int | None = None   # minutes, None for latest / mins_since
    include_current: bool = False
    filt: object = None         # extra predicate on a candidate event
    value: str | None = None    # value path for sum/max/distinct/latest


FEATURES: dict[str, Feat] = {
    "f.agents_90m": Feat("distinct", ("MFS_CASHOUT",), KEY_ACCOUNT, 90, True, value="agent_id"),
    "f.bills_20m": Feat("count", ("BILL_PAY",), KEY_ACCOUNT, 20),
    "f.card_30m": Feat("count", ("CARD_TXN",), KEY_CARD, 30),
    "f.card_cnt_5m": Feat("count", ("CARD_TXN",), KEY_CARD, 5),
    "f.card_count_10m": Feat("count", ("CARD_TXN",), KEY_CARD, 10),
    "f.card_max_120m": Feat("max", ("CARD_TXN",), KEY_CARD, 120, True, value="amount"),
    "f.card_max_30m": Feat("max", ("CARD_TXN",), KEY_CARD, 30, value="amount"),
    "f.card_txn_15m": Feat("count", ("CARD_TXN",), KEY_CARD, 15),
    "f.cash_count_60m": Feat("count", ("MFS_CASHOUT",), KEY_CUSTOMER, 60),
    "f.cash_max_45m": Feat("max", ("MFS_CASHOUT",), KEY_ACCOUNT, 45, value="amount"),
    "f.cashouts_10m": Feat("count", ("MFS_CASHOUT",), KEY_ACCOUNT, 10),
    "f.cp_senders_30m": Feat("distinct", ("TRANSFER",), KEY_PAYEE, 30, True, value="account_id"),
    "f.cust_amt_60m": Feat("sum", ("TRANSFER", "LOGIN"), KEY_CUSTOMER, 60, value="amount"),
    "f.dev_big_60m": Feat("count", ("TRANSFER", "MFS_CASHOUT"), KEY_DEVICE, 60, filt=_big),
    "f.dev_fail_30m": Feat("count", ("LOGIN",), KEY_DEVICE, 30, filt=_failed),
    "f.dev_people_60m": Feat("distinct", ("LOGIN", "TRANSFER"), KEY_DEVICE, 60, value="customer.id"),
    "f.devices_60m": Feat("distinct", ("LOGIN",), KEY_CUSTOMER, 60, value="device_id"),
    "f.failed_25m": Feat("count", ("LOGIN",), KEY_CUSTOMER, 25, filt=_failed),
    "f.last_memo": Feat("latest", ("TRANSFER",), KEY_ACCOUNT, value="memo"),
    "f.last_out_memo": Feat("latest", ("TRANSFER", "MFS_CASHOUT"), KEY_ACCOUNT, value="memo"),
    "f.last_reset_method": Feat("latest", ("PASSWORD_RESET",), KEY_CUSTOMER, value="method"),
    "f.mins_since_device_change": Feat("mins_since", ("DEVICE_CHANGE",), KEY_CUSTOMER),
    "f.mins_since_fail": Feat("mins_since", ("LOGIN",), KEY_CUSTOMER, filt=_failed),
    "f.mins_since_login": Feat("mins_since", ("LOGIN",), KEY_CUSTOMER, filt=_succeeded),
    "f.mins_since_out": Feat("mins_since", OUT4, KEY_ACCOUNT),
    "f.mins_since_reset": Feat("mins_since", ("PASSWORD_RESET",), KEY_CUSTOMER),
    "f.mins_since_sim_swap": Feat("mins_since", ("SIM_SWAP",), KEY_CUSTOMER),
    "f.new_device": Feat("latest", ("DEVICE_CHANGE",), KEY_CUSTOMER, value="new_device_id"),
    "f.out_cnt_60m": Feat("count", OUT4, KEY_ACCOUNT, 60),
    "f.out_new_sum_90m": Feat("sum", ("TRANSFER",), KEY_ACCOUNT, 90, filt=_first_seen_missing, value="amount"),
    "f.out_sum_30m_inc": Feat("sum", OUT4, KEY_ACCOUNT, 30, True, value="amount"),
    "f.payers_60m": Feat("distinct", ("TRANSFER",), KEY_PAYEE, 60, value="account_id"),
    "f.senders_15m": Feat("distinct", ("TRANSFER",), KEY_PAYEE, 15, True, value="account_id"),
    "f.senders_to_cp_60m": Feat("distinct", ("TRANSFER",), KEY_PAYEE, 60, True, value="account_id"),
    "f.small_card_10m": Feat("count", ("CARD_TXN",), KEY_CARD, 10, filt=_small),
    "f.tr_max_60m": Feat("max", ("TRANSFER",), KEY_ACCOUNT, 60, value="amount"),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = Feat("count", ("LOGIN",), KEY_CUSTOMER, _n, filt=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = Feat("count", OUT4, KEY_ACCOUNT, _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = Feat("sum", OUT4, KEY_ACCOUNT, _n, value="amount")

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

# Event-field keywords listed in the table (any event.<path> is still readable).
EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band", "event.customer.account_age_days",
    "event.customer.last_active_days", "event.customer.avg_monthly_out", "event.customer.home_geo",
    "event.geo", "event.device_id", "event.rail", "event.memo", "event.counterparty.account_id",
    "event.counterparty.bank", "event.counterparty.name", "event.counterparty.first_seen",
    "event.agent_id", "event.card_id", "event.merchant.id", "event.merchant.category",
    "event.merchant.country", "event.entry_mode", "event.biller_category", "event.source",
    "event.source_country", "event.success", "event.old_device_id", "event.new_device_id",
    "event.method", "event.beneficiary.account_id", "event.beneficiary.bank",
    "event.beneficiary.name", "event.ref_seq", "event.verdict",
}


def is_defined(keyword: str) -> bool:
    return keyword in FEATURES or keyword in BUILTINS or keyword.startswith("event.")


def is_reported(keyword: str) -> bool:
    """Facts echoed in the response: defined built-ins and features (never event.*)."""
    return keyword in FEATURES or keyword in BUILTINS


# ---- feature computation -------------------------------------------------------------------

def _feature(f: Feat, ev: dict, t_now: int, ctx):
    key_val = get_path(ev, f.key)
    if key_val is None:
        return None  # current event has no value at the key: feature is missing

    lo = t_now - f.window * 60 if f.window is not None else None

    def qualifies(e: dict) -> bool:
        k = get_path(e, f.key)
        if k is None or not strict_eq(k, key_val):
            return False
        if f.filt is not None and not f.filt(e):
            return False
        return True

    if f.agg in ("latest", "mins_since"):
        for h in reversed(ctx.history):
            if h.type in f.types and qualifies(h.ev):
                if f.agg == "mins_since":
                    return (t_now - h.t) // 60
                return get_path(h.ev, f.value)  # None -> missing, no fallback to older ones
        return None

    cands = [h.ev for h in ctx.history
             if h.type in f.types and lo <= h.t <= t_now and qualifies(h.ev)]
    if f.include_current and ev.get("type") in f.types and qualifies(ev):
        cands.append(ev)

    if f.agg == "count":
        return len(cands)
    if f.agg == "sum":
        return sum(e["amount"] for e in cands if type(e.get("amount")) is int)
    if f.agg == "max":
        vals = [e["amount"] for e in cands if type(e.get("amount")) is int]
        return max(vals) if vals else None
    if f.agg == "distinct":
        seen = set()
        for e in cands:
            v = get_path(e, f.value)
            if v is None:
                continue
            seen.add((json_type(v), v if not isinstance(v, (dict, list)) else repr(v)))
        return len(seen)
    raise ValueError(f.agg)


def _builtin(keyword: str, ev: dict, t_now: int, ctx):
    typ = ev.get("type")
    out = typ in MONEY_OUT
    if keyword == "account.balance":
        if not out:
            return None
        acct = ctx.accounts.get(ev.get("account_id"))
        return acct.available if acct is not None else None
    if keyword == "txn.hour":
        return ts_hour(ev["ts"]) if out else None
    if keyword == "txn.geo_is_home":
        if not out or ev.get("geo") is None:
            return None
        home = get_path(ev, "customer.home_geo")
        return ev["geo"] == home if home is not None else None
    if keyword == "txn.amount_pct_of_monthly_avg":
        if not out or type(ev.get("amount")) is not int:
            return None
        avg = get_path(ev, "customer.avg_monthly_out")
        avg = avg if type(avg) is int else 0
        return (ev["amount"] * 100) // max(1, avg)
    if typ != "TRANSFER":
        return None
    cp = ev.get("counterparty") or {}
    if keyword == "counterparty.is_new":
        return cp.get("first_seen") is None
    if keyword == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return None
        from datetime import date
        d = date(int(fs[0:4]), int(fs[5:7]), int(fs[8:10]))
        return (ts_date(ev["ts"]) - d).days
    if keyword == "counterparty.confirmed_fraud":
        payee = cp.get("account_id")
        return payee in ctx.confirmed_fraud if payee is not None else None
    if keyword == "counterparty.mins_since_beneficiary_add":
        payee = cp.get("account_id")
        cust = get_path(ev, "customer.id")
        if payee is None or cust is None:
            return None
        for h in reversed(ctx.history):
            if h.type == "BENEFICIARY_ADD" \
                    and strict_eq(get_path(h.ev, "customer.id"), cust) \
                    and strict_eq(get_path(h.ev, "beneficiary.account_id"), payee):
                return (t_now - h.t) // 60
        return None
    return None


def compute(keyword: str, ev: dict, ctx, t_now: int | None = None):
    if t_now is None:
        t_now = ts_epoch(ev["ts"])
    if keyword.startswith("event."):
        return get_path(ev, keyword[len("event."):])
    f = FEATURES.get(keyword)
    if f is not None:
        return _feature(f, ev, t_now, ctx)
    if keyword in BUILTINS:
        return _builtin(keyword, ev, t_now, ctx)
    return None  # anything the table does not define is missing

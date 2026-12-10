"""Built-in facts and history features (Rule Language §1.5, §1.6, §2).

History = list of HistItem for every valid, non-duplicate event already processed
in the night, in seq order, whatever decision it got.
"""
from __future__ import annotations

from dataclasses import dataclass

from .util import MISSING, get_path, is_int

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


@dataclass
class HistItem:
    seq: int
    type: str
    t: int  # epoch seconds of ts
    ev: dict


def _amount(ev):
    a = get_path(ev, "amount")
    return a if is_int(a) else MISSING


# ---------------------------------------------------------------- feature table
# Each entry: kind, types, key path, window minutes (None = no window),
# include current?, extra
FEATURES: dict[str, dict] = {}


def _f(name, kind, types, key, window=None, inc=False, **kw):
    FEATURES[name] = dict(kind=kind, types=tuple(types), key=key, window=window, inc=inc, **kw)


_not_success = lambda e: get_path(e, "success") is False  # noqa: E731
_success = lambda e: get_path(e, "success") is True  # noqa: E731

_f("f.agents_90m", "distinct", ["MFS_CASHOUT"], "account_id", 90, True, field="agent_id")
_f("f.bills_20m", "count", ["BILL_PAY"], "account_id", 20)
_f("f.card_30m", "count", ["CARD_TXN"], "card_id", 30)
_f("f.card_cnt_5m", "count", ["CARD_TXN"], "card_id", 5)
_f("f.card_count_10m", "count", ["CARD_TXN"], "card_id", 10)
_f("f.card_max_120m", "max", ["CARD_TXN"], "card_id", 120, True)
_f("f.card_max_30m", "max", ["CARD_TXN"], "card_id", 30)
_f("f.card_txn_15m", "count", ["CARD_TXN"], "card_id", 15)
_f("f.cash_count_60m", "count", ["MFS_CASHOUT"], "customer.id", 60)
_f("f.cash_max_45m", "max", ["MFS_CASHOUT"], "account_id", 45)
_f("f.cashouts_10m", "count", ["MFS_CASHOUT"], "account_id", 10)
_f("f.cp_senders_30m", "distinct", ["TRANSFER"], "counterparty.account_id", 30, True, field="account_id")
_f("f.cust_amt_60m", "sum", ["TRANSFER", "LOGIN"], "customer.id", 60)
_f("f.dev_big_60m", "count", ["TRANSFER", "MFS_CASHOUT"], "device_id", 60,
   filt=lambda e: is_int(get_path(e, "amount")) and get_path(e, "amount") >= 10000)
_f("f.dev_fail_30m", "count", ["LOGIN"], "device_id", 30, filt=_not_success)
_f("f.dev_people_60m", "distinct", ["LOGIN", "TRANSFER"], "device_id", 60, field="customer.id")
_f("f.devices_60m", "distinct", ["LOGIN"], "customer.id", 60, field="device_id")
_f("f.failed_25m", "count", ["LOGIN"], "customer.id", 25, filt=_not_success)
for _n in (20, 30, 45, 60):
    _f(f"f.failed_logins_{_n}m", "count", ["LOGIN"], "customer.id", _n, filt=_not_success)
_f("f.last_memo", "latest", ["TRANSFER"], "account_id", field="memo")
_f("f.last_out_memo", "latest", ["TRANSFER", "MFS_CASHOUT"], "account_id", field="memo")
_f("f.last_reset_method", "latest", ["PASSWORD_RESET"], "customer.id", field="method")
_f("f.mins_since_device_change", "since", ["DEVICE_CHANGE"], "customer.id")
_f("f.mins_since_fail", "since", ["LOGIN"], "customer.id", filt=_not_success)
_f("f.mins_since_login", "since", ["LOGIN"], "customer.id", filt=_success)
_f("f.mins_since_out", "since", OUT4, "account_id")
_f("f.mins_since_reset", "since", ["PASSWORD_RESET"], "customer.id")
_f("f.mins_since_sim_swap", "since", ["SIM_SWAP"], "customer.id")
_f("f.new_device", "latest", ["DEVICE_CHANGE"], "customer.id", field="new_device_id")
_f("f.out_cnt_60m", "count", OUT4, "account_id", 60)
for _n in (10, 15, 20, 25, 30):
    _f(f"f.out_count_{_n}m", "count", OUT4, "account_id", _n)
_f("f.out_new_sum_90m", "sum", ["TRANSFER"], "account_id", 90,
   filt=lambda e: get_path(e, "counterparty.first_seen") is MISSING)
_f("f.out_sum_30m_inc", "sum", OUT4, "account_id", 30, True)
for _n in (15, 30, 60, 90):
    _f(f"f.out_sum_{_n}m", "sum", OUT4, "account_id", _n)
_f("f.payers_60m", "distinct", ["TRANSFER"], "counterparty.account_id", 60, field="account_id")
_f("f.senders_15m", "distinct", ["TRANSFER"], "counterparty.account_id", 15, True, field="account_id")
_f("f.senders_to_cp_60m", "distinct", ["TRANSFER"], "counterparty.account_id", 60, True, field="account_id")
_f("f.small_card_10m", "count", ["CARD_TXN"], "card_id", 10,
   filt=lambda e: is_int(get_path(e, "amount")) and get_path(e, "amount") <= 100)
_f("f.tr_max_60m", "max", ["TRANSFER"], "account_id", 60)

BUILTIN_FACTS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}
# Event-field keywords of the table (Rule Language §2). Anything else under event.* (ts, seq,
# received_at, unknown extra fields, whole objects) is not defined by the table -> missing.
EVENT_FIELDS = {
    "event." + p for p in (
        "type", "amount", "account_id", "customer.id", "customer.segment", "customer.age_band",
        "customer.account_age_days", "customer.last_active_days", "customer.avg_monthly_out",
        "customer.home_geo", "geo", "device_id", "rail", "memo", "counterparty.account_id",
        "counterparty.bank", "counterparty.name", "counterparty.first_seen", "agent_id", "card_id",
        "merchant.id", "merchant.category", "merchant.country", "entry_mode", "biller_category",
        "source", "source_country", "success", "old_device_id", "new_device_id", "method",
        "beneficiary.account_id", "beneficiary.bank", "beneficiary.name", "ref_seq", "verdict",
    )
}
KNOWN_KEYWORDS = set(FEATURES) | BUILTIN_FACTS | EVENT_FIELDS


def window_of(name: str):
    """Window minutes encoded in a feature keyword (f.out_count_10m -> 10), else None."""
    import re
    m = re.search(r"_(\d+)m(?:_inc)?$", name)
    return int(m.group(1)) if m else None


def _typed(v):
    """Distinct-value key: values of different types differ."""
    return (type(v).__name__, v)


def compute_feature(name: str, cur: HistItem, history: list[HistItem]):
    spec = FEATURES.get(name)
    if spec is None:
        return MISSING
    key_val = get_path(cur.ev, spec["key"])
    if key_val is MISSING or isinstance(key_val, (dict, list)):
        return MISSING
    types, window, filt = spec["types"], spec["window"], spec.get("filt")
    lo = cur.t - window * 60 if window is not None else None

    def qualifies(item: HistItem) -> bool:
        if item.type not in types:
            return False
        kv = get_path(item.ev, spec["key"])
        if kv is MISSING or _typed(kv) != _typed(key_val):
            return False
        if lo is not None and not (lo <= item.t <= cur.t):
            return False
        if filt is not None and not filt(item.ev):
            return False
        return True

    kind = spec["kind"]
    if kind in ("latest", "since"):
        for item in reversed(history):
            if qualifies(item):
                if kind == "since":
                    return (cur.t - item.t) // 60
                v = get_path(item.ev, spec["field"])
                return v
            # keep scanning backwards
        return MISSING

    items = [i for i in history if qualifies(i)]
    if spec["inc"] and qualifies(cur):
        items.append(cur)
    if kind == "count":
        return len(items)
    if kind == "sum":
        return sum(a for a in (_amount(i.ev) for i in items) if a is not MISSING)
    if kind == "max":
        amts = [a for a in (_amount(i.ev) for i in items) if a is not MISSING]
        return max(amts) if amts else MISSING
    if kind == "distinct":
        vals = set()
        for i in items:
            v = get_path(i.ev, spec["field"])
            if v is not MISSING and not isinstance(v, (dict, list)):
                vals.add(_typed(v))
        return len(vals)
    return MISSING


def compute_builtin(name: str, cur: HistItem, history: list[HistItem], ctx) -> object:
    """ctx: object with .available_balance(acct), .confirmed_fraud (set), .ts_dt (datetime)."""
    ev, typ = cur.ev, cur.type
    money_out = typ in OUT4
    if name == "account.balance":
        if not money_out:
            return MISSING
        return ctx.balance_before
    if name == "txn.hour":
        return ctx.ts_dt.hour if money_out else MISSING
    if name == "txn.geo_is_home":
        geo = get_path(ev, "geo")
        if not money_out or geo is MISSING:
            return MISSING
        home = get_path(ev, "customer.home_geo")
        return geo == home if home is not MISSING else False
    if name == "txn.amount_pct_of_monthly_avg":
        if not money_out:
            return MISSING
        amt = _amount(ev)
        avg = get_path(ev, "customer.avg_monthly_out")
        if amt is MISSING:
            return MISSING
        avg = avg if is_int(avg) else 0
        return (amt * 100) // max(1, avg)
    if typ != "TRANSFER":
        return MISSING
    cp = get_path(ev, "counterparty.account_id")
    if name == "counterparty.is_new":
        cpo = ev.get("counterparty")
        if not isinstance(cpo, dict):
            return MISSING
        return cpo.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        from .util import parse_date
        fs = parse_date(get_path(ev, "counterparty.first_seen"))
        if fs is None:
            return MISSING
        return (ctx.ts_dt.date() - fs).days
    if name == "counterparty.confirmed_fraud":
        return cp is not MISSING and cp in ctx.confirmed_fraud
    if name == "counterparty.mins_since_beneficiary_add":
        cust = get_path(ev, "customer.id")
        if cp is MISSING or cust is MISSING:
            return MISSING
        for item in reversed(history):
            if (item.type == "BENEFICIARY_ADD"
                    and get_path(item.ev, "customer.id") == cust
                    and get_path(item.ev, "beneficiary.account_id") == cp):
                return (cur.t - item.t) // 60
        return MISSING
    return MISSING


def lookup_fact(name: str, cur: HistItem, history: list[HistItem], ctx, cache: dict):
    if name in cache:
        return cache[name]
    if name in EVENT_FIELDS:
        v = get_path(cur.ev, name[len("event."):])
        if isinstance(v, (dict, list)):
            v = MISSING
    elif name in FEATURES:
        v = compute_feature(name, cur, history)
    elif name in BUILTIN_FACTS:
        v = compute_builtin(name, cur, history, ctx)
    else:
        v = MISSING
    cache[name] = v
    return v

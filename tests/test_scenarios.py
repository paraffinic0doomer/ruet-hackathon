"""Scenario tests for ordering, idempotency, ledger and validation (no LLM needed).

Run: python -m pytest -q tests/test_scenarios.py
"""
import asyncio
import os

os.environ.setdefault("NW_CACHE", os.path.join(os.path.dirname(__file__), "_test_cache.json"))

import httpx  # noqa: E402
import pytest  # noqa: E402

from app.compiler import seed_cache  # noqa: E402
from app.main import app  # noqa: E402

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
CUST2 = dict(CUST, id="C-2")

RULE_HOLD_BIG = "TEST hold big transfers"
RULE_DECLINE_FREEZE = "TEST decline huge"
RULE_CONF = "TEST confirmed fraud"
seed_cache(RULE_HOLD_BIG, {"when": {"fact": "event.amount", "op": "gte", "value": 10000},
                           "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False})
seed_cache(RULE_DECLINE_FREEZE, {"when": {"fact": "event.amount", "op": "gte", "value": 50000},
                                 "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True})
seed_cache(RULE_CONF, {"when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                       "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": True})

_n = [0]


def sid():
    _n[0] += 1
    return f"T-{_n[0]}"


def ts(m, s=0):
    h = 22 + m // 60
    return f"2026-12-10T{h:02d}:{m % 60:02d}:{s:02d}+06:00"


def start(s, cap=5, gap=300, rules=None):
    return {"session_id": s, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(100), "hold_capacity_per_hour": cap,
                       "gap_timeout_ms": gap,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                                    {"account_id": "A-2", "customer_id": "C-2", "balance": 5000}],
                       "rules": {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": [{"id": f"R-{i}", "priority": 10 * (i + 1), "enabled": True, "text": t}
                                           for i, t in enumerate(rules or [])]}}}


def transfer(s, seq, m, amount, cp="X-9", rail="NPSB", acct="A-1", cust=CUST, first_seen=None):
    return {"session_id": s, "seq": seq, "type": "TRANSFER", "ts": ts(m), "received_at": ts(m),
            "customer": cust, "account_id": acct, "amount": amount, "rail": rail, "device_id": "D-1",
            "geo": "Dhaka", "counterparty": {"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen}}


def simple(s, seq, m, typ, **kw):
    e = {"session_id": s, "seq": seq, "type": typ, "ts": ts(m), "received_at": ts(m)}
    e.update(kw)
    return e


@pytest.fixture
def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def post(c, ev):
    r = await c.post("/decide", json=ev)
    return r.status_code, r.json()


def run(coro):
    return asyncio.run(coro)


def test_health(client):
    async def go():
        r = await client.get("/health")
        assert r.json() == {"status": "ok"}
    run(go())


def test_validation(client):
    async def go():
        s = sid()
        r = await client.post("/decide", content=b"{nope")
        assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
        assert await post(client, transfer("NOPE", 2, 1, 10)) == (400, {"error": "UNKNOWN_SESSION"})
        assert (await post(client, start(s)))[0] == 200
        e = transfer(s, 2, 1, 10); del e["rail"]
        assert await post(client, e) == (400, {"error": "MISSING_FIELD"})
        assert await post(client, transfer(s, 2, 1, -5)) == (400, {"error": "INVALID_FIELD"})
        assert await post(client, transfer(s, 2, 1, 10, rail="SWIFT")) == (400, {"error": "INVALID_FIELD"})
        assert await post(client, simple(s, 2, 1, "WHAT")) == (400, {"error": "UNKNOWN_TYPE"})
        assert await post(client, transfer(s, 2, 1, 10, acct="A-77")) == (400, {"error": "UNKNOWN_ACCOUNT"})
        assert await post(client, transfer(s, 2, 1, 10, rail="INTERNAL", cp="A-77")) == (400, {"error": "UNKNOWN_ACCOUNT"})
        e = transfer(s, 2, 1, 10); e["ts"] = "2026-12-10 22:01:00"
        assert await post(client, e) == (400, {"error": "INVALID_FIELD"})
        # the invalid ones did not take seq 2
        st, b = await post(client, transfer(s, 2, 1, 10))
        assert st == 200 and b["decision"] == "APPROVE" and b["balance_after"] == 99990
    run(go())


def test_duplicate_mismatch_stale_gap(client):
    async def go():
        s = sid()
        await post(client, start(s, gap=300))
        a = await post(client, transfer(s, 2, 1, 100))
        assert a == await post(client, transfer(s, 2, 1, 100))          # duplicate replays
        assert await post(client, transfer(s, 2, 1, 999)) == (409, {"error": "PAYLOAD_MISMATCH"})
        # seq 3 lost, seq 4 waits gap_timeout then proceeds
        st, b = await post(client, transfer(s, 4, 3, 100))
        assert st == 200 and b["balance_after"] == 99800
        assert await post(client, transfer(s, 3, 2, 100)) == (409, {"error": "STALE_SEQ"})
    run(go())


def test_out_of_order(client):
    async def go():
        s = sid()
        await post(client, start(s, gap=1500))
        r = await asyncio.gather(post(client, transfer(s, 3, 2, 60000)), post(client, transfer(s, 2, 1, 50000)))
        # seq 2 first: 100000-50000 = 50000; then seq 3: 60000 > 50000 -> insufficient
        assert r[1][1]["balance_after"] == 50000
        assert r[0][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"] and r[0][1]["balance_after"] == 50000
    run(go())


def test_hold_verdicts_capacity(client):
    async def go():
        s = sid()
        await post(client, start(s, cap=1, rules=[RULE_HOLD_BIG]))
        st, b = await post(client, transfer(s, 2, 1, 20000))
        assert b["decision"] == "HOLD" and b["balance_after"] == 80000 and b["matched_rules"] == ["R-0"]
        st, b = await post(client, transfer(s, 3, 2, 20000))
        assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert b["matched_rules"] == ["R-0"] and b["balance_after"] == 60000
        await post(client, simple(s, 4, 3, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
        st, b = await post(client, transfer(s, 5, 4, 100))
        assert b["balance_after"] == 80000 - 100
    run(go())


def test_freeze_and_money_in(client):
    async def go():
        s = sid()
        await post(client, start(s, rules=[RULE_DECLINE_FREEZE]))
        st, b = await post(client, transfer(s, 2, 1, 60000))
        assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        st, b = await post(client, transfer(s, 3, 2, 10))
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
        st, b = await post(client, simple(s, 4, 3, "SALARY_CREDIT", customer=CUST, account_id="A-1",
                                          amount=500, source="ACME"))
        assert b == {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                     "balance_after": 100500, "explanation": b["explanation"]}
    run(go())


def test_internal_and_confirmed_fraud(client):
    async def go():
        s = sid()
        await post(client, start(s, rules=[RULE_CONF]))
        st, b = await post(client, transfer(s, 2, 1, 1000, rail="INTERNAL", cp="A-2"))
        assert b["decision"] == "APPROVE"
        st, b = await post(client, transfer(s, 3, 2, 100, acct="A-2", cust=CUST2, cp="X-5"))
        assert b["balance_after"] == 5900 and b["facts"] == {"counterparty.confirmed_fraud": False}
        await post(client, simple(s, 4, 3, "ANALYST_VERDICT", ref_seq=3, verdict="FRAUD"))
        st, b = await post(client, transfer(s, 5, 4, 100, cp="X-5"))
        assert b["decision"] == "DECLINE" and b["facts"] == {"counterparty.confirmed_fraud": True}
    run(go())

"""Concurrent-nights smoke test against a running server, with real (uncached) rule compilation.

Usage: python -m tests.load_test --url http://localhost:8000 [--nights 6]
Each night: SESSION_START with 3 eval-rule texts (run the server with a fresh NW_CACHE), then a burst of
money events sent at once. Checks every reply is 200 within 8 s and that the compiled rules were in force
(the facts block lists the facts the rules read).
"""
import argparse
import asyncio
import time
import uuid

import httpx

from tests.compile_eval import CASES

CUST = {"id": "C-1", "segment": "ELDERLY", "age_band": "60+", "account_age_days": 900,
        "last_active_days": 400, "avg_monthly_out": 1000, "home_geo": "Rajshahi"}


def ts(m):
    return f"2026-12-10T23:{m:02d}:00+06:00"


async def night(c, url, n, run):
    sid = f"LOAD-{run}-{n}"
    texts = [CASES[(3 * n + i) % len(CASES)][0] for i in range(3)]
    # (start the server with a fresh NW_CACHE file so these texts really compile)
    rules = [{"id": f"R{i}", "priority": i, "enabled": True, "text": t} for i, t in enumerate(texts)]
    start = {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
             "config": {"night_start": ts(0), "night_end": ts(59), "hold_capacity_per_hour": 3,
                        "gap_timeout_ms": 1500,
                        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10_000_000}],
                        "rules": {"version": "L", "default": {"decision": "APPROVE", "reason": "NONE"},
                                  "rules": rules}}}
    out = []
    t0 = time.perf_counter()
    r = await c.post(url + "/decide", json=start)
    out.append(("START", r.status_code, time.perf_counter() - t0, r.json()))

    async def money(seq):
        ev = {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(seq), "received_at": ts(seq),
              "customer": CUST, "account_id": "A-1", "amount": 1000 * seq, "rail": "RTGS", "device_id": "D-1",
              "geo": "Dhaka", "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
              "memo": "prize money"}
        t = time.perf_counter()
        r = await c.post(url + "/decide", json=ev)
        return (f"seq{seq}", r.status_code, time.perf_counter() - t, r.json())
    out += await asyncio.gather(*[money(s) for s in range(2, 8)])
    return sid, out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--nights", type=int, default=6)
    a = ap.parse_args()
    run = uuid.uuid4().hex[:6]
    async with httpx.AsyncClient(timeout=30) as c:
        t0 = time.perf_counter()
        res = await asyncio.gather(*[night(c, a.url, n, run) for n in range(a.nights)])
        wall = time.perf_counter() - t0
    worst, bad = 0.0, 0
    for sid, out in res:
        for name, st, dt, body in out:
            worst = max(worst, dt)
            ok = st == 200 and dt < 8.0 and (name == "START" or body.get("facts"))
            bad += not ok
            if not ok or name in ("START", "seq2"):
                print(f"{'OK ' if ok else 'BAD'} {sid} {name:6} {st} {dt:5.2f}s "
                      f"{body.get('decision')} {body.get('matched_rules')} facts={len(body.get('facts') or {})}")
    print(f"\n{a.nights} nights, worst reply {worst:.2f}s, wall {wall:.1f}s, {bad} problem(s)")


if __name__ == "__main__":
    asyncio.run(main())

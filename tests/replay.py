"""Replay a Night file (e.g. Night_Watch_Night_0.json) and diff every graded field.

Usage:
  python -m tests.replay path/to/night.json            # in-process (ASGI)
  python -m tests.replay path/to/night.json --url URL  # against a deployed service
  add --seed to pre-seed the compile cache with the hand-compiled Night 0 rules (no API key needed)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")

NIGHT0_SEEDS = {
    "R-ATO-02": {"when": {"all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                 {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
        "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True},
    "R-ATO-03": {"when": {"all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
        "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False},
}


def seed(night):
    from app.compiler import seed_cache
    for d in night["deliveries"]:
        ev = d["event"]
        rs = ev.get("rules") or (ev.get("config") or {}).get("rules")
        if rs:
            for r in rs["rules"]:
                if r["id"] in NIGHT0_SEEDS:
                    seed_cache(r["text"], NIGHT0_SEEDS[r["id"]])


def diff(exp_status, exp, got_status, got):
    probs = []
    if exp_status != got_status:
        probs.append(f"status {got_status} != {exp_status}")
    if exp_status != 200:
        if exp.get("error") != got.get("error"):
            probs.append(f"error {got.get('error')} != {exp.get('error')}")
        return probs
    for k in GRADED:
        if k in exp and exp.get(k) != got.get(k):
            probs.append(f"{k}: got {got.get(k)!r} expected {exp.get(k)!r}")
    for k, v in (exp.get("facts") or {}).items():
        gv = (got.get("facts") or {}).get(k, "<absent>")
        if gv != v:
            probs.append(f"facts[{k}]: got {gv!r} expected {v!r}")
    return probs


async def run(night, client):
    deliveries = night["deliveries"]
    # group consecutive deliveries that share an out-of-order block
    groups, i = [], 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave") == "ooo":
            blk = [d]
            while i + 1 < len(deliveries) and deliveries[i + 1].get("wave") == "ooo" \
                    and deliveries[i + 1].get("block") == d.get("block"):
                i += 1
                blk.append(deliveries[i])
            groups.append(blk)
        else:
            groups.append([d])
        i += 1
    waves = [w for w in night.get("waves", []) if w.get("kind") == "ooo"]
    wave_idx = 0
    fails = total = 0
    for g in groups:
        if len(g) > 1 and wave_idx < len(waves):
            order = waves[wave_idx]["order"]
            wave_idx += 1
            g = sorted(g, key=lambda d: order.index(d["event"]["seq"]) if d["event"]["seq"] in order else 0)

        async def send(d, delay):
            await asyncio.sleep(delay)
            t0 = time.perf_counter()
            r = await client.post("/decide", json=d["event"], timeout=10)
            return d, r, time.perf_counter() - t0

        results = await asyncio.gather(*[send(d, k * 0.03) for k, d in enumerate(g)])
        for d, r, dt in sorted(results, key=lambda x: x[0]["event"]["seq"]):
            total += 1
            got = r.json()
            probs = diff(d["status"], d["body"], r.status_code, got)
            tag = "OK " if not probs else "BAD"
            if probs:
                fails += 1
            print(f"{tag} seq={d['event']['seq']:>3} {d['event']['type']:<15} {dt*1000:7.1f}ms {got.get('decision', got.get('error'))}")
            for p in probs:
                print("      ", p)
    print(f"\n{total - fails}/{total} responses match")
    return fails


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("night")
    ap.add_argument("--url")
    ap.add_argument("--seed", action="store_true")
    a = ap.parse_args()
    night = json.load(open(a.night, encoding="utf-8"))
    if a.url:
        async with httpx.AsyncClient(base_url=a.url) as c:
            return await run(night, c)
    if a.seed:
        seed(night)
    from app.main import app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return await run(night, c)


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main()) else 0)

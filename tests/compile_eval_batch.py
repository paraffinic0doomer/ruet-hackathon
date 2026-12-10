"""Compile all eval cases in ONE batched call (how rulesets compile at runtime)."""
import asyncio, json, sys, time
from tests.compile_eval import CASES, canon_when
from app.compiler import _llm_batch, canonical

async def main():
    items = [(f"T{i}", t) for i, (t, _) in enumerate(CASES)]
    t0 = time.perf_counter()
    res = await _llm_batch(items)
    dt = time.perf_counter() - t0
    ok = 0
    for i, (t, exp) in enumerate(CASES):
        got = res.get(f"T{i}", {"error": "missing"})
        g = canonical(dict(got, when=canon_when(got.get("when")))) if "when" in got else canonical(got)
        good = canonical(dict(exp, when=canon_when(exp["when"]))) == g
        ok += good
        if not good:
            print("BAD", t[:90]); print("   exp", canonical(exp)); print("   got", canonical(got))
    print(f"{ok}/{len(CASES)} correct in one call, {dt:.1f}s")

asyncio.run(main())

"""Night Watch HTTP service: GET /health, POST /decide."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .compiler import warm_up
from .session import Store, ack
from .validation import MONEY, Invalid, validate_structure

logging.basicConfig(level=os.environ.get("NW_LOG", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("nw")

store = Store()
SAFETY_S = float(os.environ.get("NW_SAFETY_TIMEOUT", "7.7"))


async def _sweeper():
    while True:
        await asyncio.sleep(60)
        store.sweep()


async def _keep_warm():
    """Warm the LLM client + prompt cache at boot, then every 25 min (cache TTL is 1 h)."""
    while True:
        await warm_up()
        await asyncio.sleep(25 * 60)


@asynccontextmanager
async def lifespan(_app):
    tasks = [asyncio.create_task(_sweeper())]
    if os.environ.get("NW_WARMUP", "1") != "0":
        tasks.append(asyncio.create_task(_keep_warm()))
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Night Watch", version="2.0", lifespan=lifespan)


def err(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def _reject_constant(name):
    raise ValueError(f"non-JSON constant {name}")


def parse_body(raw: bytes):
    """Strict JSON: valid UTF-8, no NaN/Infinity. Raises ValueError otherwise."""
    return json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"service": "night-watch", "sessions": len(store.sessions)}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = parse_body(raw)
    except Exception:
        return err(400, "MALFORMED_JSON")
    try:
        validate_structure(ev)
    except Invalid as e:
        return err(e.status, e.code)

    sid, typ, seq = ev["session_id"], ev["type"], ev["seq"]
    if typ == "SESSION_START" and seq != 1:
        return err(400, "INVALID_FIELD")  # seq 1 is always SESSION_START, and only it
    sess = store.sessions.get(sid)
    if sess is None:
        if typ != "SESSION_START":
            return err(400, "UNKNOWN_SESSION")
        sess = store.create(ev)

    if typ in MONEY:
        if ev["account_id"] not in sess.accounts:
            return err(400, "UNKNOWN_ACCOUNT")
        if typ == "TRANSFER" and ev["rail"] == "INTERNAL" and ev["counterparty"]["account_id"] not in sess.accounts:
            return err(400, "UNKNOWN_ACCOUNT")

    try:
        status, body = await asyncio.wait_for(asyncio.shield(sess.submit(ev)), timeout=SAFETY_S)
    except asyncio.TimeoutError:  # should not happen: the pipeline is deadline-aware
        log.error("[%s] seq %s exceeded the safety timeout", sid, seq)
        status, body = 200, ack()
    return JSONResponse(body, status_code=status)

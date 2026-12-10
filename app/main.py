"""Night Watch HTTP service: GET /health, POST /decide."""
from __future__ import annotations

import asyncio
import json
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .session import Store
from .validation import MONEY, Invalid, validate_structure

logging.basicConfig(level=os.environ.get("NW_LOG", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("nw")

app = FastAPI(title="Night Watch", version="1.0")
store = Store()
REQUEST_BUDGET_S = float(os.environ.get("NW_REQUEST_BUDGET", "7.6"))


def err(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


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
        ev = json.loads(raw)
    except Exception:
        return err(400, "MALFORMED_JSON")
    try:
        validate_structure(ev)
    except Invalid as e:
        return err(e.status, e.code)

    sid, typ = ev["session_id"], ev["type"]
    sess = store.sessions.get(sid)
    if sess is None:
        if typ != "SESSION_START":
            return err(400, "UNKNOWN_SESSION")
        if ev["seq"] != 1:
            return err(400, "INVALID_FIELD")
        sess = store.create(ev)

    if typ in MONEY:
        if ev["account_id"] not in sess.accounts:
            return err(400, "UNKNOWN_ACCOUNT")
        if typ == "TRANSFER" and ev.get("rail") == "INTERNAL":
            if ev["counterparty"]["account_id"] not in sess.accounts:
                return err(400, "UNKNOWN_ACCOUNT")

    try:
        status, body = await asyncio.wait_for(asyncio.shield(sess.submit(ev)), timeout=REQUEST_BUDGET_S)
    except asyncio.TimeoutError:
        log.error("[%s] seq %s exceeded request budget", sid, ev["seq"])
        status, body = 200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
    return JSONResponse(body, status_code=status)

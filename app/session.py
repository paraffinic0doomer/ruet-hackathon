"""Per-night state: reorder buffer, idempotency, ledger, decision pipeline.

All of this runs on one asyncio event loop, so mutations are naturally
serialized; each session processes its events strictly in seq order.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from .compiler import CompileError, CompiledRuleset, compile_ruleset
from .engine import facts_read, run_rules
from .features import HistItem, lookup_fact
from .util import MISSING, epoch, get_path, parse_ts
from .validation import MONEY_IN, MONEY_OUT

log = logging.getLogger("nw.session")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def payload_key(ev: dict) -> str:
    """Canonical payload used to detect duplicates vs PAYLOAD_MISMATCH.
    received_at is network metadata (never used by any rule), so it is excluded."""
    e = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(e, sort_keys=True, ensure_ascii=False)


class Pending:
    __slots__ = ("ev", "fut", "arrived", "pkey", "compile_task")

    def __init__(self, ev, fut, pkey):
        self.ev = ev
        self.fut = fut
        self.arrived = time.monotonic()
        self.pkey = pkey
        self.compile_task = None


class _Ctx:
    __slots__ = ("balance_before", "confirmed_fraud", "ts_dt")


class Session:
    def __init__(self, sid: str):
        self.sid = sid
        self.config: dict = {}
        self.gap_s = 1.5
        self.hold_cap = 0
        self.accounts: dict[str, int] = {}       # available balance
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}          # seq -> open hold
        self.holds_per_hour: dict[str, int] = {}
        self.confirmed_fraud: set[str] = set()
        self.history: list[HistItem] = []
        self.by_seq: dict[int, HistItem] = {}
        self.responses: dict[int, tuple[int, dict]] = {}
        self.pkeys: dict[int, str] = {}
        self.pending: dict[int, Pending] = {}
        self.skipped: set[int] = set()
        self.next_seq = 1
        self.ruleset: CompiledRuleset | None = None
        self.ruleset_reads: list[str] = []
        self.timer: asyncio.TimerHandle | None = None
        self.pumping = False

    # ------------------------------------------------------------ intake
    async def submit(self, ev: dict) -> tuple[int, dict]:
        seq = ev["seq"]
        pk = payload_key(ev)
        if seq in self.responses:
            if self.pkeys.get(seq) != pk:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return self.responses[seq]
        if seq in self.pending:
            p = self.pending[seq]
            if p.pkey != pk:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(p.fut)
        if seq < self.next_seq or seq in self.skipped:
            return 409, {"error": "STALE_SEQ"}
        fut = asyncio.get_running_loop().create_future()
        p = Pending(ev, fut, pk)
        if ev["type"] == "RULES_UPDATE":
            # start compiling right away, even if the event has to wait its turn
            p.compile_task = asyncio.ensure_future(self._compile(ev["rules"]))
        self.pending[seq] = p
        self._kick()
        return await asyncio.shield(fut)

    async def _compile(self, rules):
        try:
            return await compile_ruleset(rules)
        except CompileError as e:
            log.warning("[%s] compile failed: %s", self.sid, e)
            return None
        except Exception as e:  # pragma: no cover
            log.exception("[%s] compile crashed: %s", self.sid, e)
            return None

    def _kick(self):
        if not self.pumping:
            self.pumping = True
            asyncio.ensure_future(self._pump())

    async def _pump(self):
        try:
            while True:
                while self.next_seq in self.pending:
                    p = self.pending[self.next_seq]
                    try:
                        status, body = await self._process(p)
                    except Exception as e:  # never leave a request hanging
                        log.exception("[%s] processing seq %s crashed: %s", self.sid, self.next_seq, e)
                        status, body = 200, dict(ACK)
                    seq = self.next_seq
                    self.responses[seq] = (status, body)
                    self.pkeys[seq] = p.pkey
                    del self.pending[seq]
                    self.next_seq += 1
                    if not p.fut.done():
                        p.fut.set_result((status, body))
                if not self.pending:
                    self._cancel_timer()
                    return
                # gap: wait for the missing seq, at most gap_timeout after the oldest waiter arrived
                oldest = min(p.arrived for p in self.pending.values())
                delay = max(0.0, oldest + self.gap_s - time.monotonic())
                if delay <= 0:
                    first = min(self.pending)
                    for s in range(self.next_seq, first):
                        self.skipped.add(s)
                    log.info("[%s] gave up seq %s..%s", self.sid, self.next_seq, first - 1)
                    self.next_seq = first
                    continue
                self._arm_timer(delay)
                return
        finally:
            self.pumping = False

    def _arm_timer(self, delay):
        self._cancel_timer()
        self.timer = asyncio.get_running_loop().call_later(delay, self._kick)

    def _cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    # ------------------------------------------------------------ processing
    async def _process(self, p: Pending) -> tuple[int, dict]:
        ev = p.ev
        typ = ev["type"]
        ts_dt = parse_ts(ev["ts"])
        item = HistItem(ev["seq"], typ, epoch(ts_dt), ev)

        if typ == "SESSION_START":
            # config was installed at creation; compile the initial ruleset
            rs = await self._compile(self.config.get("rules"))
            self._append(item)
            if rs is None:
                self.ruleset = None
                self._set_default_only(self.config.get("rules"))
                return 422, {"error": "COMPILATION_FAILED"}
            self._install(rs)
            return 200, dict(ACK)

        if typ == "RULES_UPDATE":
            rs = await p.compile_task if p.compile_task else await self._compile(ev["rules"])
            self._append(item)
            if rs is None:
                return 422, {"error": "COMPILATION_FAILED"}  # previous ruleset stays in force
            self._install(rs)
            return 200, dict(ACK)

        if typ == "ANALYST_VERDICT":
            self._verdict(ev)
            self._append(item)
            return 200, dict(ACK)

        if typ in MONEY_IN:
            acct = ev["account_id"]
            self.accounts[acct] = self.accounts.get(acct, 0) + ev["amount"]
            self._append(item)
            return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                         "actions": [], "balance_after": self.accounts[acct],
                         "explanation": f"Money in: credited {ev['amount']} to {acct}."}

        if typ in MONEY_OUT:
            body = self._money_out(item, ts_dt)
            self._append(item)
            return 200, body

        # every other non-money event
        self._append(item)
        return 200, dict(ACK)

    def _append(self, item: HistItem):
        self.history.append(item)
        self.by_seq[item.seq] = item

    def _set_default_only(self, rules):
        default = (rules or {}).get("default") if isinstance(rules, dict) else None
        self.ruleset = CompiledRuleset(None, default or {"decision": "APPROVE", "reason": "NONE"}, [])
        self.ruleset_reads = []

    def _install(self, rs: CompiledRuleset):
        self.ruleset = rs
        reads: list[str] = []
        for r in rs.rules:
            if r["enabled"]:
                facts_read(r["when"], reads)
        self.ruleset_reads = reads

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        target = self.by_seq.get(ref)
        if target is None or ref >= ev["seq"]:
            return
        if ev["verdict"] == "FRAUD" and target.type == "TRANSFER":
            cp = get_path(target.ev, "counterparty.account_id")
            if cp is not MISSING:
                self.confirmed_fraud.add(cp)
        hold = self.holds.pop(ref, None)
        if hold is None:
            return
        if ev["verdict"] == "FRAUD":
            self.accounts[hold["acct"]] = self.accounts.get(hold["acct"], 0) + hold["amount"]
        else:  # LEGIT: capture; internal transfer credits the receiver now
            if hold.get("to"):
                self.accounts[hold["to"]] = self.accounts.get(hold["to"], 0) + hold["amount"]

    def _money_out(self, item: HistItem, ts_dt) -> dict:
        ev = item.ev
        acct, amount = ev["account_id"], ev["amount"]
        avail = self.accounts.get(acct, 0)
        if acct in self.frozen:
            return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                    "actions": [], "balance_after": avail,
                    "explanation": f"DECLINE: account {acct} is frozen."}
        if avail < amount:
            return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                    "actions": [], "balance_after": avail,
                    "explanation": f"DECLINE: available balance {avail} is lower than amount {amount}."}

        ctx = _Ctx()
        ctx.balance_before = avail
        ctx.confirmed_fraud = self.confirmed_fraud
        ctx.ts_dt = ts_dt
        cache: dict = {}
        history = self.history

        def get(name):
            return lookup_fact(name, item, history, ctx, cache)

        res = run_rules(self.ruleset, get)
        if res is None:
            decision, reasons, matched, freeze = "APPROVE", ["NONE"], [], False
        else:
            decision, reasons, matched, freeze = res

        facts = {}
        for name in self.ruleset_reads:
            v = get(name)
            facts[name] = None if v is MISSING else v

        # step 5: hold capacity (per Dhaka clock hour of the event)
        if decision == "HOLD":
            hour = ev["ts"][:13]
            used = self.holds_per_hour.get(hour, 0)
            if used >= self.hold_cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.holds_per_hour[hour] = used + 1

        # step 6: freeze
        actions = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        # step 7: money effect
        to = None
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            to = get_path(ev, "counterparty.account_id")
            to = None if to is MISSING else to
        if decision == "APPROVE":
            self.accounts[acct] = avail - amount
            if to is not None:
                self.accounts[to] = self.accounts.get(to, 0) + amount
        elif decision == "HOLD":
            self.accounts[acct] = avail - amount
            self.holds[item.seq] = {"acct": acct, "amount": amount, "to": to}

        fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        who = ", ".join(matched) if matched else "default"
        expl = f"{decision} by {who} ({', '.join(reasons)})"
        if fact_txt:
            expl += f"; facts: {fact_txt}."
        return {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
                "actions": actions, "balance_after": self.accounts.get(acct, 0),
                "facts": facts, "explanation": expl}


class Store:
    def __init__(self):
        self.sessions: dict[str, Session] = {}

    def create(self, ev: dict) -> Session:
        s = Session(ev["session_id"])
        cfg = ev["config"]
        s.config = cfg
        s.gap_s = max(0, cfg.get("gap_timeout_ms", 1500)) / 1000.0
        s.hold_cap = cfg.get("hold_capacity_per_hour", 0)
        for a in cfg.get("accounts", []):
            s.accounts[a["account_id"]] = a["balance"]
        self.sessions[s.sid] = s
        return s

"""Per-night state: reorder buffer, idempotency, ledger, decision pipeline.

Everything runs on one asyncio event loop, so mutations are naturally serialized; each session
processes its events strictly in seq order through a single "pump".

Rule compilation never blocks a reply past its deadline:
  * compiling starts the moment a SESSION_START / RULES_UPDATE arrives (even out of order);
  * SESSION_START waits for it at most START_WAIT_S, RULES_UPDATE not at all, and both answer the
    plain ACK (the only expected answer, Rule Language §1.8);
  * an unfinished compile stays "pending"; the first money-out event that reaches the rule engine
    waits for it, bounded by the earliest deadline among the requests waiting on this night;
  * the ruleset in force is the newest one that compiled successfully, in seq order (a failed
    RULES_UPDATE leaves the previous one in force; a failed SESSION_START leaves the default).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time

from .compiler import CompileError, CompiledRuleset, compile_ruleset, default_only
from .engine import facts_read, run_rules
from .features import HistItem, lookup_fact
from .util import MISSING, epoch, get_path, parse_ts
from .validation import MONEY_IN, MONEY_OUT, documented

log = logging.getLogger("nw.session")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
# Grader timeout is 8 s, measured on its side: leave room for a fresh TCP + TLS handshake and the
# round trip from Bangladesh (~0.3 s each way to a US server).
REQUEST_BUDGET_S = float(os.environ.get("NW_REQUEST_BUDGET", "6.5"))
START_WAIT_S = float(os.environ.get("NW_START_WAIT", "5.5"))
SESSION_TTL_S = float(os.environ.get("NW_SESSION_TTL", "1800"))       # forget a night 30 min after its end
IDLE_TTL_S = float(os.environ.get("NW_IDLE_TTL", "21600"))            # or 6 h after its last event, if no SESSION_END
# Extra wait on top of gap_timeout_ms before giving a missing seq up. A wave's events are sent within 100 ms,
# and a late copy of a dropped event arrives at least 4 s after its slot was given up (Problem Statement §6),
# so 2 s of tolerance cannot mistake a late copy for an on-time event, yet it absorbs a request that the
# network delayed (a lost TCP SYN alone costs about 1 s).
GAP_SLACK_S = float(os.environ.get("NW_GAP_SLACK", "2.0"))


def ack() -> dict:
    return dict(ACK, reason_codes=["NONE"], matched_rules=[], actions=[])


def payload_key(ev: dict) -> str:
    """Canonical payload used to tell a duplicate from a PAYLOAD_MISMATCH.
    received_at is network metadata (no rule or pipeline step uses it), so it is excluded."""
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True, ensure_ascii=False)


class Pending:
    __slots__ = ("ev", "fut", "arrived", "pkey", "compile_task")

    def __init__(self, ev, fut, pkey):
        self.ev = ev
        self.fut = fut
        self.arrived = time.monotonic()
        self.pkey = pkey
        self.compile_task: asyncio.Task | None = None


class _Ctx:
    __slots__ = ("balance_before", "confirmed_fraud", "ts_dt")


async def _compile(sid: str, rules) -> CompiledRuleset | None:
    try:
        return await compile_ruleset(rules)
    except CompileError as e:
        log.error("[%s] ruleset compile failed: %s", sid, e)
    except Exception as e:  # pragma: no cover
        log.exception("[%s] ruleset compile crashed: %s", sid, e)
    return None


class Session:
    def __init__(self, sid: str, cfg: dict):
        self.sid = sid
        self.config = cfg
        self.gap_s = max(0, cfg.get("gap_timeout_ms", 1500)) / 1000.0 + GAP_SLACK_S
        self.hold_cap = cfg.get("hold_capacity_per_hour", 0)
        self.accounts: dict[str, int] = {a["account_id"]: a["balance"] for a in cfg.get("accounts", [])}
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}            # seq -> open hold
        self.holds_per_hour: dict[str, int] = {}    # "YYYY-MM-DDTHH" (Dhaka) -> final HOLDs
        self.confirmed_fraud: set[str] = set()      # payee account ids
        self.history: list[HistItem] = []
        self.by_seq: dict[int, HistItem] = {}
        self.responses: dict[int, tuple[int, dict]] = {}
        self.pkeys: dict[int, str] = {}
        self.pending: dict[int, Pending] = {}
        self.skipped: set[int] = set()
        self.next_seq = 1
        self.ruleset: CompiledRuleset = default_only(cfg.get("rules"))
        self.ruleset_reads: list[str] = []
        self.rs_pending: list[tuple[int, asyncio.Task]] = []  # compiles of processed events, oldest first
        self.timer: asyncio.TimerHandle | None = None
        self.pumping = False
        self.ended = False
        self.last_seen = time.monotonic()

    # ------------------------------------------------------------ intake
    async def submit(self, ev: dict) -> tuple[int, dict]:
        seq = ev["seq"]
        self.last_seen = time.monotonic()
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
        p = Pending(ev, asyncio.get_running_loop().create_future(), pk)
        if ev["type"] == "SESSION_START":
            p.compile_task = asyncio.ensure_future(_compile(self.sid, self.config.get("rules")))
        elif ev["type"] == "RULES_UPDATE":
            # compile right away, even if the event has to wait for its turn
            p.compile_task = asyncio.ensure_future(_compile(self.sid, ev["rules"]))
        self.pending[seq] = p
        self._kick()
        return await asyncio.shield(p.fut)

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
                        status, body = 200, ack()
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
                oldest = min(x.arrived for x in self.pending.values())
                delay = oldest + self.gap_s - time.monotonic()
                if delay <= 0:
                    first = min(self.pending)
                    self.skipped.update(range(self.next_seq, first))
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

    def _deadline(self) -> float:
        """Latest moment we may still spend before the earliest waiting request must be answered."""
        if not self.pending:
            return time.monotonic()
        return min(x.arrived for x in self.pending.values()) + REQUEST_BUDGET_S

    # ------------------------------------------------------------ rulesets
    def _install(self, rs: CompiledRuleset):
        self.ruleset = rs
        reads: list[str] = []
        for r in rs.rules:
            if r["enabled"]:
                facts_read(r["when"], reads)
        self.ruleset_reads = reads

    def _absorb_done(self):
        """Install the newest finished, successful compile; drop the older ones it supersedes."""
        keep: list[tuple[int, asyncio.Task]] = []
        for seq, task in self.rs_pending:
            if not task.done():
                keep.append((seq, task))
                continue
            rs = task.result()
            if rs is not None:
                self._install(rs)
                keep = []  # an older compile still running is superseded by this one
                log.info("[%s] ruleset of seq %s in force (%d rules)", self.sid, seq, len(rs.rules))
            else:
                log.error("[%s] ruleset of seq %s failed; previous ruleset stays in force", self.sid, seq)
        self.rs_pending = keep

    async def _rules_ready(self):
        """Before the rule engine runs: wait (bounded) for compiles still in flight."""
        if not self.rs_pending:
            return
        remaining = self._deadline() - time.monotonic()
        tasks = [t for _, t in self.rs_pending if not t.done()]
        if tasks and remaining > 0:
            await asyncio.wait(tasks, timeout=remaining)
        self._absorb_done()
        if self.rs_pending:
            log.warning("[%s] compile still running at deadline; deciding with the ruleset in force", self.sid)

    # ------------------------------------------------------------ processing
    async def _process(self, p: Pending) -> tuple[int, dict]:
        ev = p.ev
        typ = ev["type"]
        ts_dt = parse_ts(ev["ts"])
        item = HistItem(ev["seq"], typ, epoch(ts_dt), documented(ev))   # extra fields are ignored (§7.2)

        if typ in ("SESSION_START", "RULES_UPDATE"):
            task = p.compile_task
            if typ == "SESSION_START":
                wait = p.arrived + START_WAIT_S - time.monotonic()
                if not task.done() and wait > 0:
                    await asyncio.wait([task], timeout=wait)
            self.rs_pending.append((ev["seq"], task))
            self._absorb_done()
            self._append(item)
            return 200, ack()

        if typ == "ANALYST_VERDICT":
            self._verdict(ev)
            self._append(item)
            return 200, ack()

        if typ in MONEY_IN:
            acct = ev["account_id"]
            self.accounts[acct] = self.accounts.get(acct, 0) + ev["amount"]
            self._append(item)
            return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                         "balance_after": self.accounts[acct],
                         "explanation": f"Money in: {ev['amount']} Taka credited to {acct}; rules are not run."}

        if typ in MONEY_OUT:
            body = await self._money_out(item, ts_dt)
            self._append(item)
            return 200, body

        if typ == "SESSION_END":
            self.ended = True
        self._append(item)
        return 200, ack()

    def _append(self, item: HistItem):
        self.history.append(item)
        self.by_seq[item.seq] = item

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        target = self.by_seq.get(ref)
        if target is None or ref >= ev["seq"]:
            return  # never processed, given up, or still in the future: no effect
        if ev["verdict"] == "FRAUD" and target.type == "TRANSFER":
            cp = get_path(target.ev, "counterparty.account_id")
            if cp is not MISSING:
                self.confirmed_fraud.add(cp)
        hold = self.holds.pop(ref, None)
        if hold is None:
            return  # not a HOLD, or already resolved
        if ev["verdict"] == "FRAUD":   # released back to the sender
            self.accounts[hold["acct"]] = self.accounts.get(hold["acct"], 0) + hold["amount"]
        elif hold["to"] is not None:   # LEGIT: captured; INTERNAL credits the receiver now
            self.accounts[hold["to"]] = self.accounts.get(hold["to"], 0) + hold["amount"]

    async def _money_out(self, item: HistItem, ts_dt) -> dict:
        ev = item.ev
        acct, amount = ev["account_id"], ev["amount"]
        avail = self.accounts.get(acct, 0)
        # step 2: frozen account
        if acct in self.frozen:
            return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [], "actions": [],
                    "balance_after": avail, "explanation": f"Declined: account {acct} is frozen for the night."}
        # step 3: funds
        if avail < amount:
            return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                    "actions": [], "balance_after": avail,
                    "explanation": f"Declined: available balance {avail} Taka is lower than the amount {amount} Taka."}

        # step 4: rule engine
        await self._rules_ready()
        ctx = _Ctx()
        ctx.balance_before = avail
        ctx.confirmed_fraud = self.confirmed_fraud
        ctx.ts_dt = ts_dt
        cache: dict = {}
        history = self.history

        def get(name):
            return lookup_fact(name, item, history, ctx, cache)

        decision, reasons, matched, freeze = run_rules(self.ruleset, get)
        facts = {}
        for name in self.ruleset_reads:
            v = get(name)
            facts[name] = None if v is MISSING else v
        note = ""

        # step 5: hold capacity (per Dhaka clock hour in which the held event happened)
        if decision == "HOLD":
            hour = ev["ts"][:13]
            used = self.holds_per_hour.get(hour, 0)
            if used >= self.hold_cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
                note = f" Analyst capacity for hour {hour[11:13]}:00 is used up ({used}/{self.hold_cap}), so approved."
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

        who = "rules " + ", ".join(matched) if matched else "the ruleset default (no rule matched)"
        expl = f"{decision} by {who}, reasons {', '.join(reasons)}.{note}"
        if facts:
            expl += " Facts: " + ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in facts.items()) + "."
        if actions:
            expl += f" Account {acct} frozen."
        return {"decision": decision, "reason_codes": reasons, "matched_rules": matched, "actions": actions,
                "balance_after": self.accounts.get(acct, 0), "facts": facts, "explanation": expl}


class Store:
    def __init__(self):
        self.sessions: dict[str, Session] = {}

    def create(self, ev: dict) -> Session:
        s = Session(ev["session_id"], ev["config"])
        self.sessions[s.sid] = s
        return s

    def sweep(self):
        """Forget nights that ended long ago (bounded memory over a 48 h evaluation)."""
        now = time.monotonic()
        for sid, s in list(self.sessions.items()):
            if not s.pending and now - s.last_seen > IDLE_TTL_S:   # SESSION_END never came
                del self.sessions[sid]
                continue
            if s.ended and not s.pending:
                if not hasattr(s, "_ended_at"):
                    s._ended_at = now
                elif now - s._ended_at > SESSION_TTL_S:
                    del self.sessions[sid]

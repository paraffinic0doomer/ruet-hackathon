"""English rule text -> compiled rule (Rule Language §1.7, §1.8).

Pipeline per rule text:
  cache hit? -> done (exact text, memory + JSON file; deterministic across nights)
  else       -> N LLM samples in parallel (NW_VOTES) -> normalise -> deterministic outcome override
             -> verify.check() against the text -> vote among consistent samples
             -> if no sample is consistent, one more round; then fall back to the majority sample.

A ruleset compiles rule by rule (Anthropic: one call per rule, all in parallel, for latency;
Groq: one batched call per ruleset, to respect small token-per-minute limits). A rule that
cannot be compiled is dropped (logged) instead of failing the whole ruleset: the other rules
still decide correctly, which always scores better than a 422 with default-only rules.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from collections import Counter
from pathlib import Path

from .prompt import COMPACT_PROMPT
from .verify import check, text_outcome

log = logging.getLogger("nw.compiler")

PROVIDER = os.environ.get("NW_PROVIDER") or (
    "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "groq" if os.environ.get("GROQ_API_KEY") else "anthropic")
MODEL = os.environ.get("NW_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("NW_EFFORT", "low")
# "off": no thinking (Claude Haiku 5.5 accepts {"type":"disabled"} at effort high or below; Claude Opus 5.5 rejects it)
THINKING = os.environ.get("NW_THINKING", "").lower()
VOTES = max(1, int(os.environ.get("NW_VOTES", "1")))  # parallel primary samples per rule
HEDGE_MODEL = os.environ.get("NW_HEDGE_MODEL", "claude-haiku-5-5")  # backup model; "" disables
HEDGE_AFTER_S = float(os.environ.get("NW_HEDGE_AFTER", "5.0"))  # fire the backup if no answer by then
CALL_TIMEOUT_S = float(os.environ.get("NW_CALL_TIMEOUT", "12"))
COMPILE_CAP_S = float(os.environ.get("NW_COMPILE_CAP", "25"))  # hard cap for one ruleset
GROQ_MODELS = [m.strip() for m in os.environ.get(
    "NW_GROQ_MODELS", "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b").split(",") if m.strip()]
GROQ_EFFORT = os.environ.get("NW_GROQ_EFFORT", "low")
CACHE_PATH = Path(os.environ.get("NW_CACHE", Path(__file__).resolve().parent.parent / "data" / "compile_cache.json"))

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
FIELDS = ("when", "decision", "reason", "freeze", "stop")


class CompileError(Exception):
    pass


class CompiledRuleset:
    def __init__(self, version, default, rules, failed=()):
        self.version = version
        self.default = default
        self.rules = rules  # sorted: id, priority, enabled, when, decision, reason, freeze, stop
        self.failed = list(failed)  # ids of rules that could not be compiled (dropped)


def default_only(rs) -> CompiledRuleset:
    d = rs.get("default") if isinstance(rs, dict) else None
    return CompiledRuleset(None, d or {"decision": "APPROVE", "reason": "NONE"}, [])


# ------------------------------------------------------------------ cache
_cache: dict[str, dict] = {}


def _key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_cache():
    try:
        if CACHE_PATH.exists():
            _cache.update(json.loads(CACHE_PATH.read_text(encoding="utf-8")))
            log.info("loaded %d cached rule compilations", len(_cache))
    except Exception as e:  # pragma: no cover
        log.warning("cache load failed: %s", e)


def _save_cache():
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_cache, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CACHE_PATH)
    except Exception as e:  # pragma: no cover
        log.warning("cache save failed: %s", e)


def seed_cache(text: str, compiled: dict):
    _cache[_key(text)] = {"text": text, **normalise(compiled)}


_load_cache()


# ------------------------------------------------------------------ normalisation
def _num(v):
    """LLMs sometimes write 50000.0; every number of a ruleset is a whole number."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_num(x) for x in v]
    return v


def _norm_cond(c, depth=0):
    if depth > 12 or not isinstance(c, dict):
        raise CompileError("bad condition")
    for k in ("all", "any"):
        if k in c:
            if not isinstance(c[k], list):
                raise CompileError("bad group")
            return {k: [_norm_cond(x, depth + 1) for x in c[k]]}
    if "not" in c:
        return {"not": _norm_cond(c["not"], depth + 1)}
    fact, op = c.get("fact"), c.get("op")
    if not isinstance(fact, str) or op not in OPS:
        raise CompileError(f"bad leaf {c!r}")
    if op == "is_missing":
        return {"fact": fact, "op": op, "value": None}
    if "value" not in c:
        raise CompileError("leaf without value")
    v = _num(c["value"])
    if op in ("in", "not_in", "contains_any") and not isinstance(v, list):
        raise CompileError("list operator without list")
    return {"fact": fact, "op": op, "value": v}


def _simplify(c):
    """Single-child all/any is the same condition as its child: canonical form for votes."""
    for k in ("all", "any"):
        if k in c:
            kids = [_simplify(x) for x in c[k]]
            return kids[0] if len(kids) == 1 else {k: kids}
    if "not" in c:
        return {"not": _simplify(c["not"])}
    return c


def normalise(out: dict) -> dict:
    if not isinstance(out, dict):
        raise CompileError("not an object")
    then = out.get("then") if isinstance(out.get("then"), dict) else {}
    dec = out.get("decision", then.get("decision"))
    reason = out.get("reason", then.get("reason"))
    freeze = out.get("freeze", then.get("freeze", False))
    stop = out.get("stop")
    if dec not in DECISIONS or reason not in REASONS or not isinstance(stop, bool):
        raise CompileError("bad outcome")
    when = _simplify(_norm_cond(out.get("when")))
    freeze = bool(freeze) and dec == "DECLINE"
    return {"when": when, "decision": dec, "reason": reason, "freeze": freeze, "stop": stop}


def apply_text_outcome(text: str, rule: dict) -> dict:
    """The outcome is said with fixed words; when the text is unambiguous it wins over the LLM."""
    said = text_outcome(text)
    r = dict(rule)
    for k in ("decision", "reason", "stop"):
        if k in said and r[k] != said[k]:
            log.warning("outcome %s overridden by text: %s -> %s", k, r[k], said[k])
            r[k] = said[k]
    r["freeze"] = bool(said.get("freeze", r["freeze"])) and r["decision"] == "DECLINE"
    return r


def canonical(c: dict) -> str:
    return json.dumps(c, sort_keys=True, ensure_ascii=False)


# ------------------------------------------------------------------ LLM backends
_anthropic = None
_http = None
_cooldown: dict[str, float] = {}


def _extract(out: str) -> dict:
    """First complete JSON object in the text (tolerates prose or a second object after it)."""
    out = out or ""
    dec = json.JSONDecoder()
    for i, ch in enumerate(out):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(out, i)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    raise CompileError("no json in output")


async def _anthropic_call(user: str, model: str | None = None) -> dict:
    global _anthropic
    if _anthropic is None:
        import anthropic
        _anthropic = anthropic.AsyncAnthropic(max_retries=1, timeout=CALL_TIMEOUT_S)
    model = model or MODEL
    extra = {"thinking": {"type": "disabled"}} if THINKING == "off" and "haiku" in model else {}
    resp = await _anthropic.messages.create(
        model=model, max_tokens=8000, **extra,
        system=[{"type": "text", "text": COMPACT_PROMPT, "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
        output_config={"effort": EFFORT},
        messages=[{"role": "user", "content": user}],
    )
    if resp.stop_reason == "refusal":
        raise CompileError("refusal")
    return _extract("".join(b.text for b in resp.content if getattr(b, "type", "") == "text"))


async def _groq_call(user: str) -> dict:
    global _http
    import httpx
    if _http is None:
        _http = httpx.AsyncClient(base_url="https://api.groq.com/openai/v1", timeout=CALL_TIMEOUT_S,
                                  headers={"Authorization": "Bearer " + os.environ["GROQ_API_KEY"]})
    now = time.monotonic()
    models = [m for m in GROQ_MODELS if _cooldown.get(m, 0) <= now]
    if not models:
        first = min(GROQ_MODELS, key=lambda m: _cooldown.get(m, 0))
        await asyncio.sleep(max(0.0, _cooldown.get(first, 0) - now))
        models = [first]
    last = None
    for model in models:
        body = {"model": model, "temperature": 0, "max_completion_tokens": 6000,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": COMPACT_PROMPT}, {"role": "user", "content": user}]}
        if model.startswith("openai/gpt-oss"):
            body["reasoning_effort"] = GROQ_EFFORT
        if model.startswith("qwen/"):
            body["reasoning_format"] = "hidden"
        try:
            r = await _http.post("/chat/completions", json=body)
        except Exception as e:
            last = e
            continue
        if r.status_code == 200:
            try:
                return _extract(r.json()["choices"][0]["message"].get("content"))
            except Exception as e:
                last = e
                continue
        if r.status_code in (413, 429):
            ra = r.headers.get("retry-after")
            _cooldown[model] = time.monotonic() + (float(ra) if ra else 20.0)
        last = CompileError(f"{model} {r.status_code}: {r.text[:160]}")
        log.warning("groq %s -> %s", model, r.status_code)
    raise CompileError(f"all groq models failed: {last!r}")


async def _llm(items: list[tuple[str, str]], model: str | None = None) -> dict[str, dict]:
    """[(id, text)] -> {id: raw rule dict}. Raises on transport failure."""
    user = json.dumps([{"id": i, "text": t} for i, t in items], ensure_ascii=False)
    out = await (_groq_call(user) if PROVIDER == "groq" else _anthropic_call(user, model))
    rules = out.get("rules") if isinstance(out, dict) else None
    if rules is None and isinstance(out, dict) and "when" in out and len(items) == 1:
        rules = [dict(out, id=items[0][0])]
    res = {}
    for i, r in enumerate(rules or []):
        if isinstance(r, dict):
            rid = r.get("id")
            if rid is None and len(rules) == len(items):
                rid = items[i][0]
            res[rid] = r
    return res


# ------------------------------------------------------------------ sampling + voting
def _candidate(text: str, raw) -> tuple[dict, list[str]] | None:
    try:
        rule = apply_text_outcome(text, normalise(raw))
    except Exception as e:
        log.info("invalid sample: %s", e)
        return None
    return rule, check(text, rule)


def _pick(cands: list[tuple[dict, list[str]]]) -> tuple[dict, bool]:
    """Majority among consistent candidates; else majority among all. -> (rule, consistent?)"""
    good = [c for c, p in cands if not p]
    pool = good or [c for c, _ in cands]
    best = Counter(canonical(c) for c in pool).most_common(1)[0][0]
    return json.loads(best), bool(good)


async def _sample(todo: dict[str, str]) -> dict[str, list]:
    """todo: key -> text. One round of VOTES samples. -> key -> [(rule, problems)]."""
    keys = list(todo)
    out: dict[str, list] = {k: [] for k in keys}
    if PROVIDER == "groq":
        batches = [[(f"T{i}", todo[k]) for i, k in enumerate(keys)]]
        idmap = [{f"T{i}": k for i, k in enumerate(keys)}]
    else:  # one call per rule: latency = slowest single rule, not the sum
        batches = [[("R", todo[k])] for k in keys]
        idmap = [{"R": k} for k in keys]
    jobs, owners = [], []
    for b, m in zip(batches, idmap):
        for _ in range(VOTES):
            jobs.append(_llm(b))
            owners.append(m)
    results = await asyncio.gather(*jobs, return_exceptions=True)
    for res, m in zip(results, owners):
        if isinstance(res, Exception):
            log.warning("llm call failed: %r", res)
            continue
        for rid, raw in res.items():
            k = m.get(rid)
            if k is not None:
                c = _candidate(todo[k], raw)
                if c is not None:
                    out[k].append(c)
    return out


async def _rule_hedged(k: str, text: str):
    """One rule. The primary model (NW_MODEL, most accurate) starts at once; if no checker-consistent
    answer has arrived after HEDGE_AFTER_S, the backup model (NW_HEDGE_MODEL, fastest) starts too.
    The FIRST consistent answer wins and the other calls are cancelled: primary accuracy in the
    normal case, backup latency in the slow tail. Two rounds at most; then the best inconsistent
    answer rather than nothing."""
    collected: list = []
    for attempt in range(2):
        tasks = {asyncio.ensure_future(_llm([("R", text)])) for _ in range(VOTES)}
        hedged = not HEDGE_MODEL or HEDGE_MODEL == MODEL
        if attempt == 1 and not hedged:  # second round: both at once
            tasks.add(asyncio.ensure_future(_llm([("R", text)], HEDGE_MODEL)))
            hedged = True
        loop = asyncio.get_running_loop()
        hedge_at = loop.time() + HEDGE_AFTER_S
        try:
            while tasks:
                timeout = None if hedged else max(0.0, hedge_at - loop.time())
                done, tasks = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done and not hedged:
                    log.info("hedging with %s: %s", HEDGE_MODEL, text[:60])
                    tasks.add(asyncio.ensure_future(_llm([("R", text)], HEDGE_MODEL)))
                    hedged = True
                    continue
                for fut in done:
                    try:
                        res = fut.result()
                    except Exception as e:
                        log.warning("llm call failed: %r", e)
                        continue
                    c = _candidate(text, res.get("R")) if res else None
                    if c is None:
                        continue
                    collected.append(c)
                    if not c[1]:
                        _cache[k] = {"text": text, **c[0]}
                        return
                    log.warning("inconsistent sample (%s): %s", c[1], text[:80])
                if not tasks and not hedged:  # primary failed fast: fire the backup now
                    tasks.add(asyncio.ensure_future(_llm([("R", text)], HEDGE_MODEL)))
                    hedged = True
        finally:
            for t in tasks:
                t.cancel()
    if collected:
        rule, _ = _pick(collected)
        log.warning("using best unverified translation for: %s | problems: %s", text[:80], collected[0][1])
        _cache[k] = {"text": text, **rule}


async def warm_up():
    """Prime the HTTP client, TLS and the provider's prompt cache for both models (boot + keep-alive),
    so the first night after a deploy does not pay a ~6 s cold start."""
    probe = [("R", "If the amount is 1 Taka or more, approve it with no fraud reason and keep checking the rest.")]
    models = [MODEL] + ([HEDGE_MODEL] if HEDGE_MODEL and HEDGE_MODEL != MODEL and PROVIDER != "groq" else [])
    for m in models:
        t0 = time.monotonic()
        try:
            await _llm(probe, m if PROVIDER != "groq" else None)
            log.info("warm-up %s ok in %.1fs", m, time.monotonic() - t0)
        except Exception as e:
            log.warning("warm-up %s failed: %r", m, e)


async def _compile_missing(todo: dict[str, str]):
    """Fill the cache for todo (key -> text)."""
    if PROVIDER != "groq":
        await asyncio.gather(*[_rule_hedged(k, t) for k, t in todo.items()])
        _save_cache()
        return
    pending = dict(todo)
    collected: dict[str, list] = {k: [] for k in todo}
    for attempt in range(2):
        if not pending:
            break
        got = await _sample(pending)
        for k, cands in got.items():
            collected[k].extend(cands)
            if cands and any(not p for _, p in collected[k]):
                rule, _ = _pick(collected[k])
                _cache[k] = {"text": todo[k], **rule}
                del pending[k]
        if pending:
            log.warning("%d rule(s) without a consistent translation after round %d", len(pending), attempt + 1)
    for k in list(pending):
        if collected[k]:
            rule, _ = _pick(collected[k])
            log.warning("using best unverified translation for: %s | problems: %s",
                        todo[k][:80], collected[k][0][1])
            _cache[k] = {"text": todo[k], **rule}
            del pending[k]
    _save_cache()


_inflight: dict[str, asyncio.Future] = {}


async def compile_texts(texts: list[str]) -> list[dict | None]:
    """Compile every text (deduplicated across concurrent nights). None for a text that failed."""
    keys = [_key(t) for t in texts]
    todo = {k: t for k, t in zip(keys, texts) if k not in _cache and k not in _inflight}
    if todo:
        fut = asyncio.ensure_future(_compile_missing(todo))
        for k in todo:
            _inflight[k] = fut
        fut.add_done_callback(lambda _f, ks=list(todo): [_inflight.pop(x, None) for x in ks])
    waits = {id(f): f for k in keys if k not in _cache and (f := _inflight.get(k)) is not None}
    for f in waits.values():
        try:
            await asyncio.shield(f)
        except Exception as e:
            log.warning("compile batch failed: %r", e)
    return [{x: _cache[k][x] for x in FIELDS} if k in _cache else None for k in keys]


async def compile_ruleset(rs: dict) -> CompiledRuleset:
    """Raises CompileError only when nothing usable came out (every rule failed)."""
    if not isinstance(rs, dict):
        raise CompileError("ruleset not object")
    rules = [r for r in (rs.get("rules") or []) if isinstance(r, dict)]
    default = rs.get("default") or {"decision": "APPROVE", "reason": "NONE"}
    # disabled rules are skipped completely: no need to compile them
    live = [r for r in rules if r.get("enabled", True) is not False]
    try:
        compiled = await asyncio.wait_for(compile_texts([str(r.get("text", "")) for r in live]), COMPILE_CAP_S)
    except Exception as e:
        raise CompileError(f"compile failed: {e!r}") from e
    out, failed = [], []
    for r, c in zip(live, compiled):
        if c is None:
            failed.append(r.get("id"))
            continue
        out.append({"id": r["id"], "priority": r.get("priority", 0), "enabled": True, **c})
    if live and not out:
        raise CompileError("no rule could be compiled")
    if failed:
        log.error("ruleset %s: rules %s dropped (not compiled)", rs.get("version"), failed)
    out.sort(key=lambda r: (r["priority"], r["id"]))
    return CompiledRuleset(rs.get("version"), default, out, failed)


async def _llm_once(text: str) -> dict:
    """Single-rule compile without cache, through the production (hedged) path. For eval scripts."""
    k = "eval:" + _key(text)
    _cache.pop(k, None)
    await _rule_hedged(k, text)
    if k not in _cache:
        raise CompileError("invalid output")
    got = _cache.pop(k)
    return {x: got[x] for x in FIELDS}

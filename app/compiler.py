"""English rule text -> compiled rule, via Claude (Rule Language §1.7, §1.8).

Design:
  * one LLM call per rule text, all rules of a ruleset compiled in parallel;
  * results cached by exact text (memory + JSON file), so repeated texts across
    nights cost nothing and answers are deterministic;
  * structural validator on every LLM answer; invalid -> retry; optional
    self-consistency voting (NW_VOTES) over canonicalised JSON;
  * if anything fails within the deadline -> CompileError -> HTTP 422.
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

log = logging.getLogger("nw.compiler")

MODEL = os.environ.get("NW_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("NW_EFFORT", "low")
VOTES = int(os.environ.get("NW_VOTES", "1"))
DEADLINE_S = float(os.environ.get("NW_COMPILE_DEADLINE", "7.0"))
CACHE_PATH = Path(os.environ.get("NW_CACHE", Path(__file__).resolve().parent.parent / "data" / "compile_cache.json"))
SPEC_PATH = Path(__file__).resolve().parent.parent / "docs" / "spec" / "rule_language.txt"

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}


class CompileError(Exception):
    pass


class CompiledRuleset:
    def __init__(self, version, default, rules):
        self.version = version
        self.default = default
        self.rules = rules  # sorted list of dicts: id, priority, enabled, when, decision, reason, freeze, stop


# ------------------------------------------------------------------ cache
_cache: dict[str, dict] = {}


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


def _key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def seed_cache(text: str, compiled: dict):
    _cache[_key(text)] = {"text": text, **compiled}


_load_cache()

# ------------------------------------------------------------------ validation


def _valid_cond(c, depth=0) -> bool:
    if depth > 8 or not isinstance(c, dict) or len(c) == 0:
        return False
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        return len(c) == 1 and isinstance(c[k], list) and all(_valid_cond(x, depth + 1) for x in c[k])
    if "not" in c:
        return len(c) == 1 and _valid_cond(c["not"], depth + 1)
    if "fact" in c and "op" in c:
        if not isinstance(c["fact"], str) or c["op"] not in OPS:
            return False
        op, v = c["op"], c.get("value")
        if op in ("in", "not_in", "contains_any") and not isinstance(v, list):
            return False
        if op != "is_missing" and "value" not in c:
            return False
        return True
    return False


def _simplify(c):
    """Flatten single-child all/any (semantically identical) so votes and caches compare equal."""
    if isinstance(c, dict):
        for k in ("all", "any"):
            if k in c and isinstance(c[k], list):
                kids = [_simplify(x) for x in c[k]]
                if len(kids) == 1:
                    return kids[0]
                return {k: kids}
        if "not" in c:
            return {"not": _simplify(c["not"])}
        if c.get("op") == "is_missing":
            return {"fact": c.get("fact"), "op": "is_missing", "value": None}
    return c


def normalise(out: dict) -> dict:
    if not isinstance(out, dict):
        raise CompileError("not an object")
    when = out.get("when")
    dec = out.get("decision")
    reason = out.get("reason")
    stop = out.get("stop")
    freeze = bool(out.get("freeze", False))
    if not _valid_cond(when):
        raise CompileError("bad condition")
    if dec not in DECISIONS or reason not in REASONS or not isinstance(stop, bool):
        raise CompileError("bad outcome")
    if dec != "DECLINE":
        freeze = False
    when = _simplify(when)
    return {"when": when, "decision": dec, "reason": reason, "freeze": freeze, "stop": stop}


def canonical(c: dict) -> str:
    return json.dumps(c, sort_keys=True, ensure_ascii=False)


# ------------------------------------------------------------------ LLM backends
from .prompt import COMPACT_PROMPT  # noqa: E402

PROVIDER = os.environ.get("NW_PROVIDER", "groq" if os.environ.get("GROQ_API_KEY") else "anthropic")
GROQ_MODELS = [m.strip() for m in os.environ.get(
    "NW_GROQ_MODELS", "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b").split(",") if m.strip()]
GROQ_EFFORT = os.environ.get("NW_GROQ_EFFORT", "low")

_JSON_RE = re.compile(r"\{.*\}", re.S)
_client = None
_http = None
# model -> monotonic time until which it is considered rate-limited
_cooldown: dict[str, float] = {}


def _extract(out: str) -> dict:
    m = _JSON_RE.search(out or "")
    if not m:
        raise CompileError("no json in output")
    return json.loads(m.group(0))


async def _groq_call(user: str) -> dict:
    global _http
    import httpx
    if _http is None:
        _http = httpx.AsyncClient(base_url="https://api.groq.com/openai/v1", timeout=DEADLINE_S,
                                  headers={"Authorization": "Bearer " + os.environ["GROQ_API_KEY"]})
    now = time.monotonic()
    models = [m for m in GROQ_MODELS if _cooldown.get(m, 0) <= now]
    if not models:
        # everything is rate-limited: wait for the first model to cool down (bounded by the caller's deadline)
        first = min(GROQ_MODELS, key=lambda m: _cooldown.get(m, 0))
        await asyncio.sleep(max(0.0, _cooldown.get(first, 0) - now))
        models = [first] + [m for m in GROQ_MODELS if m != first]
    last = None
    for model in models:
        body = {"model": model, "temperature": 0, "max_completion_tokens": 4000,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": COMPACT_PROMPT},
                             {"role": "user", "content": user}]}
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


async def _anthropic_call(user: str) -> dict:
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.AsyncAnthropic(max_retries=1, timeout=DEADLINE_S)
    resp = await _client.messages.create(
        model=MODEL, max_tokens=8000,
        system=[{"type": "text", "text": COMPACT_PROMPT, "cache_control": {"type": "ephemeral"}}],
        output_config={"effort": EFFORT},
        messages=[{"role": "user", "content": user}],
    )
    if resp.stop_reason == "refusal":
        raise CompileError("refusal")
    return _extract("".join(b.text for b in resp.content if getattr(b, "type", "") == "text"))


async def _llm_batch(items: list[tuple[str, str]]) -> dict[str, dict]:
    """items: [(id, text)] -> {id: normalised compiled rule}; invalid entries omitted."""
    user = json.dumps([{"id": i, "text": t} for i, t in items], ensure_ascii=False)
    out = await (_groq_call(user) if PROVIDER == "groq" else _anthropic_call(user))
    rules = out.get("rules") if isinstance(out, dict) else None
    if rules is None and isinstance(out, dict) and "when" in out and len(items) == 1:
        rules = [dict(out, id=items[0][0])]
    res = {}
    for r in rules or []:
        try:
            res[r.get("id")] = normalise(r)
        except Exception:
            pass
    return res


async def _llm_once(text: str) -> dict:
    """Single-rule compile (used by the eval script)."""
    res = await _llm_batch([("R", text)])
    if "R" not in res:
        raise CompileError("invalid output")
    return res["R"]


# ------------------------------------------------------------------ public API
_inflight: dict[str, asyncio.Future] = {}


def _from_cache(k):
    c = _cache[k]
    return {x: c[x] for x in ("when", "decision", "reason", "freeze", "stop")}


async def _run_batch(todo: dict[str, str]):
    """todo: cache key -> text. Fills the cache; retries leftovers once."""
    remaining = dict(todo)
    for attempt in range(2):
        if not remaining:
            break
        keys = list(remaining)
        items = [(f"T{i}", remaining[k]) for i, k in enumerate(keys)]
        n = max(1, VOTES)
        outs = await asyncio.gather(*[_llm_batch(items) for _ in range(n)], return_exceptions=True)
        outs = [o for o in outs if isinstance(o, dict)]
        for i, k in enumerate(keys):
            cands = [o[f"T{i}"] for o in outs if f"T{i}" in o]
            if cands:
                best = json.loads(Counter(canonical(c) for c in cands).most_common(1)[0][0])
                _cache[k] = {"text": remaining[k], **best}
                del remaining[k]
    _save_cache()
    if remaining:
        raise CompileError(f"{len(remaining)} rule(s) could not be compiled")


async def compile_texts(texts: list[str]) -> list[dict]:
    keys = [_key(t) for t in texts]
    todo = {k: t for k, t in zip(keys, texts) if k not in _cache and k not in _inflight}
    if todo:
        fut = asyncio.ensure_future(_run_batch(todo))
        for k in todo:
            _inflight[k] = fut
        fut.add_done_callback(lambda _f, ks=list(todo): [_inflight.pop(x, None) for x in ks])
    waits = {id(f): f for k in keys if k not in _cache and (f := _inflight.get(k)) is not None}
    for f in waits.values():
        try:
            await asyncio.shield(f)
        except Exception:
            pass
    missing = [k for k in keys if k not in _cache]
    if missing:
        raise CompileError(f"{len(missing)} rule(s) not compiled")
    return [_from_cache(k) for k in keys]


async def compile_ruleset(rs: dict) -> CompiledRuleset:
    if not isinstance(rs, dict):
        raise CompileError("ruleset not object")
    rules = [r for r in (rs.get("rules") or []) if isinstance(r, dict)]
    default = rs.get("default") or {"decision": "APPROVE", "reason": "NONE"}
    texts = [r.get("text", "") for r in rules]
    try:
        compiled = await asyncio.wait_for(compile_texts(texts), timeout=DEADLINE_S)
    except CompileError:
        raise
    except Exception as e:
        raise CompileError(f"compile failed: {e!r}") from e
    out = [{"id": r["id"], "priority": r.get("priority", 0), "enabled": bool(r.get("enabled", True)), **c}
           for r, c in zip(rules, compiled)]
    out.sort(key=lambda r: (r["priority"], r["id"]))
    return CompiledRuleset(rs.get("version"), default, out)

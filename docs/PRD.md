# PRD — Night Watch (Byte City AI Hackathon, RUET CSE Fest 2K27, Mission 01)

## 1. Problem
Byte City Bank streams every event of many simulated "nights" to our HTTP service. For each event we must
put it in its place in the night, keep the bank's state (balances, holds, freezes, history), apply the live
fraud ruleset (written in **spoken English**, replaceable mid-night) and answer synchronously with the one
correct response. Delivery is messy (out of order, duplicated, late, lost). Graded field-by-field against a
reference implementation on hidden nights.

## 2. Goals & success metrics
| Dimension (marks) | What it takes | Our approach |
|---|---|---|
| Facts & features (18) | Exact values of every built-in fact / feature read by enabled rules | Table-driven feature engine mirroring the keyword table 1:1 |
| Rule engine (14) | Correct translation + evaluation | LLM compiler with spec-in-prompt + validator + cache; strict-typed evaluator |
| Concurrency (12) | Parallel nights, rushes of ~30 requests | Single asyncio loop; per-session serialized pump; no cross-session locks |
| Out-of-order (12) | Reorder buffer, gap timeout, STALE_SEQ | Per-session buffer keyed by seq, gap timer from oldest waiter |
| Consequences/Taka (12) | Apply official rules exactly | No extra checks of our own (spec: they make answers wrong) |
| Ledger (10) | Available balance, holds, verdicts, INTERNAL credits | Pipeline steps 1–7 exactly as §10.2 |
| Idempotency (9) | Duplicates replay first answer; PAYLOAD_MISMATCH | Response store per seq; payload canonicalised (minus `received_at`) |
| Validation (7) | 400 codes | Declarative schema per event type |
| Isolation (6) | No state leak between sessions | `Session` object per `session_id` |

Non-goals: frontend, persistence across restarts, auth.

## 3. API
* `GET /health` → `{"status":"ok"}`
* `POST /decide` → one event in, one response out (Problem Statement §7–§8).

## 4. Architecture
```
HTTP (FastAPI/uvicorn, 1 worker)
  └─ validate_structure()        400 MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE
  └─ session lookup              400 UNKNOWN_SESSION, UNKNOWN_ACCOUNT
  └─ Session.submit()            409 PAYLOAD_MISMATCH / STALE_SEQ, duplicate replay
        reorder buffer ──► pump (strict seq order) ──► _process()
                                                       ├─ SESSION_START / RULES_UPDATE → compile (422 on failure)
                                                       ├─ ANALYST_VERDICT → release/capture hold, confirmed_fraud
                                                       ├─ money in  → credit, APPROVE
                                                       └─ money out → frozen? funds? rules → capacity → freeze → apply
  compiler: English → JSON rule (Groq gpt-oss-120b → qwen3.8-27b → gpt-oss-20b fallback; one batched call per ruleset; cached by text; validated; optional voting)
  features: keyword table → FEATURES dict (count / sum / max / distinct / latest / since)
  engine:   strict typed operators, all/any/not, priority+id order, stop flag
```

### Ordering algorithm
* `next_seq` per session. An arriving event with `seq == next_seq` is processed immediately, then any buffered
  successors. Events ahead of a gap wait.
* Gap timer fires `gap_timeout_ms` after the **oldest** waiting event arrived; then every missing seq below the
  lowest buffered seq is given up (recorded as skipped) and processing continues. Late copies → `409 STALE_SEQ`.
* Invalid (400) events never enter the buffer, so they never take a seq's turn. A 422 does take its turn.
* `SESSION_START` / `RULES_UPDATE` compilation starts on **arrival**, not on its turn, hiding LLM latency.

### Rule compilation
* Prompt = the desk's conventions + the full keyword table (key, window, current-event inclusion of every feature)
  + worked examples; byte-stable so the provider caches it.
* Per rule text: cache → `NW_VOTES` parallel samples → normalise → outcome read from the text's fixed words →
  `verify.check` (numbers, quoted values, windows, outcome) → majority among consistent samples; one more round
  if none is consistent; then best effort. Anthropic: one call per rule in parallel; Groq: one batched call.
* Partial success: a rule that cannot be compiled is dropped alone. Unknown keywords evaluate as missing.
* Never a 422 in practice: compile starts on arrival; SESSION_START waits ≤ 6 s then ACKs; RULES_UPDATE ACKs at
  once; the first money-out event reaching the engine waits for the compile within its own deadline, else
  decides with the ruleset in force.

### Decision combination (clarified by the organizers)
Rules run in (priority, id) order; `stop` on a matching rule ends evaluation. Final decision = strictest among
matched rules (DECLINE > HOLD > APPROVE). reason_codes = reasons of only those matched rules whose decision is the
winning one, in evaluation order (deduped, `NONE` dropped if others exist). matched_rules lists every matched rule.
Switchable via `NW_COMBINE=first`.

## 5. Risks & mitigations
| Risk | Mitigation |
|---|---|
| LLM latency > 8 s on SESSION_START | Groq (~1–4 s per ruleset), cache, 7 s deadline, compile-on-arrival for updates |
| Groq free tier = 8k tokens/min per model | Compact prompt (~3k tokens), one call per ruleset, rotate across 3 models, wait for cooldown within deadline; upgrade to Groq Dev tier for grading |
| LLM mistranslation | Spec in prompt, explicit convention rules, validator, optional voting |
| Free-tier cold start / restart | Health check allows 90 s; state is per-night so a restart only costs in-flight nights |
| Ambiguous combine semantics | Configurable env switch |

## 6. Test plan
* `tests/replay.py` replays a Night file (in-process or against a URL) and diffs every graded field.
* `tests/test_scenarios.py` covers validation, duplicates, mismatch, gaps, stale, ooo, holds, capacity, verdicts,
  freeze, INTERNAL transfers, confirmed fraud.
* `tests/compile_eval.py` checks the LLM compiler on paraphrased rules with known answers.

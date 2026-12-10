# Night Watch — real-time fraud rule engine

Byte City AI Hackathon · RUET CSE Fest 2K27 · Mission 01 (online preliminary).

An HTTP service that receives every event of many simulated banking nights, puts each night back in order,
keeps balances / holds / freezes / history per night, turns the bank's **spoken-English fraud rules** into exact
JSON rules (with Claude), evaluates them deterministically, and answers every event synchronously.

* `GET /health` → `{"status":"ok"}`
* `POST /decide` → one event in, one decision out

See [docs/PRD.md](docs/PRD.md) for the design and [docs/spec/](docs/spec/) for the problem text.

## Layout
| Path | What |
|---|---|
| `app/main.py` | FastAPI endpoints, validation → session routing |
| `app/validation.py` | Event schema, 400 error codes |
| `app/session.py` | Reorder buffer, gap timeout, idempotency, ledger, the 7-step decision pipeline |
| `app/features.py` | Every built-in fact and `f.*` feature of the keyword table |
| `app/engine.py` | Strict-typed operators, all/any/not, rule ordering, stop, combination |
| `app/compiler.py` | English → JSON rule via Claude, validator, voting, cache |
| `tests/` | Night replay harness, scenario tests, compiler eval |

## Run locally
```bash
pip install -r requirements.txt
echo "GROQ_API_KEY=gsk_..." > .env
uvicorn app.main:app --port 8000 --workers 1
python -m tests.replay tests/Night_Watch_Night_0.json --url http://localhost:8000
python -m pytest -q tests/test_scenarios.py
python -m tests.compile_eval
```

## Configuration (env)
| Var | Default | Meaning |
|---|---|---|
| `GROQ_API_KEY` | – | Rule compilation via Groq (default provider when set) |
| `NW_PROVIDER` | `groq` if GROQ_API_KEY set | `groq` or `anthropic` |
| `NW_GROQ_MODELS` | `openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b` | Tried in order; rate-limited models are skipped |
| `ANTHROPIC_API_KEY` | – | Only for `NW_PROVIDER=anthropic` |
| `NW_MODEL` | `claude-opus-5-5` | Compiler model |
| `NW_EFFORT` | `low` | Compiler effort (latency vs. care) |
| `NW_VOTES` | `1` | Parallel samples per rule, majority vote |
| `NW_COMPILE_DEADLINE` | `7.0` | Seconds before a compile is declared failed (422) |
| `NW_COMBINE` | `severity` | How several matched rules combine: `severity` or `first` |

## Deploy (Render)
1. Push this folder to GitHub.
2. Render → New → Blueprint (uses `render.yaml`) or New → Web Service → Docker.
3. Set `GROQ_API_KEY` in the service's Environment tab.
4. Keep **one** instance and one worker: night state is in memory.
5. Check `https://<app>.onrender.com/health`, then replay Night 0 against it with `--url`.

<p align="center">
  <img src="docs/img/banner.svg" alt="Night Watch - real-time fraud rule engine for Byte City Bank" width="100%">
</p>

# Night Watch

Night Watch is a small HTTP service that guards a simulated bank, Byte City Bank, during busy nights.

Every bank event of the night (logins, SIM swaps, transfers, card payments, cash-outs and more) is sent to it,
one request at a time. For each event it must:

1. put the event back in its correct place in the night, because events arrive late, twice, out of order or not at all;
2. keep the bank's books right: balances, held money, frozen accounts and the history of the night;
3. apply the bank's fraud rules, which are written in plain spoken English and can change in the middle of the night;
4. answer with the one correct decision, within 8 seconds.

Built for the Byte City AI Hackathon, RUET CSE Fest 2K27, Mission 01 (online preliminary).

**Live service:** `https://nightwatch.216-45-53-62.sslip.io`

| Method | Path | What it does |
|---|---|---|
| `GET` | `/health` | Returns `{"status":"ok"}` |
| `POST` | `/decide` | Takes one event as JSON, returns one decision as JSON |

<p align="center">
  <img src="docs/img/results.svg" alt="Results: 18 of 18 rules translated exactly, Night 0 7 of 7, worst reply 5.1 s under load, 21 spec tests and 13 live checks passing" width="100%">
</p>

---

## The idea in one picture

The hard part of this problem is that the rules are written in English. We use a language model only to
**translate** each rule once into a small, exact JSON rule. After that, every decision is made by plain,
deterministic Python code. The model never decides anything about money.

```mermaid
flowchart LR
    A["Rule in English<br/>'If the SIM was swapped 60 minutes ago or less ...'"] --> B["Rule compiler<br/>Claude + checks"]
    B --> C["Exact JSON rule<br/>mins_since_sim_swap lte 60"]
    D["Bank event<br/>transfer of 15000 Taka"] --> E["Rule engine<br/>plain Python"]
    C --> E
    E --> F["Decision<br/>HOLD, ACCOUNT_TAKEOVER"]
```

---

## Architecture

```mermaid
flowchart TB
    G["Grader"] -->|"HTTPS"| P["Caddy<br/>TLS certificate"]
    P --> API["main.py<br/>parse and validate"]

    subgraph Service["Night Watch service - one process"]
        API --> S["session.py<br/>one Session per night"]
        S --> O["Reorder buffer<br/>puts events in seq order"]
        O --> PIPE["Decision pipeline<br/>ledger, holds, freezes"]
        PIPE --> ENG["engine.py<br/>evaluates rules"]
        ENG --> FEAT["features.py<br/>facts from the night's history"]
        S --> COMP["compiler.py<br/>English to JSON rules"]
        COMP --> VER["verify.py<br/>checks each translation"]
        COMP --> CACHE[("Compile cache<br/>one entry per rule text")]
    end

    COMP -->|"only for new rule texts"| LLM["Claude API<br/>Opus 5.5, Haiku 5.5 backup"]
```

| File | Job |
|---|---|
| [app/main.py](app/main.py) | The two endpoints. Strict JSON parsing, routing to the right night. |
| [app/validation.py](app/validation.py) | Checks every field of every event type. Produces the 400 error codes. |
| [app/session.py](app/session.py) | One object per night: ordering, duplicates, balances, holds, freezes, the decision pipeline. |
| [app/features.py](app/features.py) | Every fact a rule can read, written as data that mirrors the official keyword table. |
| [app/engine.py](app/engine.py) | Evaluates conditions with strict types, runs rules in priority order, combines results. |
| [app/compiler.py](app/compiler.py) | Turns English rule text into JSON rules with Claude. Caching, backup model, partial success. |
| [app/verify.py](app/verify.py) | Checks a translation against its English text without any AI. |
| [app/prompt.py](app/prompt.py) | The instructions and keyword table given to the model. |

---

## The life of one event

Events of one night can arrive in any order. Each night keeps a small waiting room and processes events strictly
in sequence order. If an event is missing, the night waits for it for `gap_timeout_ms` (1.5 seconds) plus a
2 second network tolerance, then gives it up and moves on. A copy that shows up later is rejected as stale.

The tolerance is safe because the spec promises that the events of one wave are sent within 100 ms of each other,
and that a late copy of a dropped event arrives at least 4 seconds after its slot was given up. So the extra wait
never lets a real late copy in, but it does save an on-time event whose request the network delayed.

A request can still be lost or held up for several seconds on the internet path before it reaches the server (for
example a dropped connection packet that the client resends). That happens outside the service: in our tests the
same bursts sent from next to the server were always processed in order, with no event given up.

```mermaid
sequenceDiagram
    participant G as Grader
    participant N as Night Watch
    participant Q as Night queue

    G->>N: seq 4 arrives first
    N->>Q: wait, seq 3 is missing
    G->>N: seq 3 arrives
    N->>Q: process 3, then 4
    N-->>G: answer for 3
    N-->>G: answer for 4
    G->>N: seq 3 again (duplicate)
    N-->>G: same answer as the first time
    Note over N,Q: seq 5 never arrives
    G->>N: seq 6 arrives
    N->>Q: wait up to 1.5 s + 2 s tolerance for seq 5, then give it up
    N-->>G: answer for 6
    G->>N: seq 5 arrives late
    N-->>G: 409 STALE_SEQ
```

---

## How a payment is decided

Every money event goes through the same steps, in this order. The first step that gives an answer ends it,
except that the last three steps always follow the rule engine.

```mermaid
flowchart TD
    A["Money event"] --> B{"Money coming in?<br/>salary or remittance"}
    B -->|"yes"| B1["Credit it. APPROVE."]
    B -->|"no"| C{"Account frozen?"}
    C -->|"yes"| C1["DECLINE: ACCOUNT_FROZEN"]
    C -->|"no"| D{"Enough balance?"}
    D -->|"no"| D1["DECLINE: INSUFFICIENT_FUNDS"]
    D -->|"yes"| E["Run the live rules"]
    E --> F{"Decision is HOLD and<br/>this hour's analyst capacity is used up?"}
    F -->|"yes"| F1["APPROVE: HOLD_CAPACITY_EXCEEDED"]
    F -->|"no"| G{"DECLINE by a rule<br/>that says freeze?"}
    F1 --> H
    G -->|"yes"| G1["Freeze the account for the night"]
    G -->|"no"| H["Apply the money and store the answer"]
    G1 --> H
```

What each decision does to the money:

| Decision | Effect on the sender's available balance |
|---|---|
| APPROVE | The amount is taken out. An internal transfer is credited to the receiver at once. |
| HOLD | The amount is reserved until an analyst decides. LEGIT keeps it taken, FRAUD gives it back. |
| DECLINE | Nothing changes. |

---

## How English rules become exact rules

Rules arrive when a night starts and whenever the risk desk sends an update. Each rule text is compiled once
and cached, so the same text never costs a second call.

```mermaid
flowchart TD
    T["Rule text in English"] --> C{"Seen this exact text before?"}
    C -->|"yes"| DONE["Use the cached rule"]
    C -->|"no"| P["Ask Claude Opus 5.5"]
    P --> W{"Answer within 4 seconds?"}
    W -->|"no"| H["Also ask Claude Haiku 5.5"]
    W -->|"yes"| V
    H --> V["Check the answer against the text"]
    V --> K{"Numbers, quoted values, time windows<br/>and outcome all match the text?"}
    K -->|"yes"| SAVE["Save to cache and use it"]
    K -->|"no"| R["Ask again, keep the best answer"]
    R --> SAVE
```

The checks in [app/verify.py](app/verify.py) work because the bank always speaks its rules the same way:

* the outcome uses fixed words ("decline it", "as mule activity", "freeze the account", "don't check any further rules"),
  so these are read straight from the text;
* numbers are always written in digits, so a translation that drops or changes a number is caught;
* free text values are always in double quotes, so a missing or invented value is caught.

Translation never makes a reply late. A night's first reply goes out without waiting for a slow compile,
and the first payment that needs the rules waits for them only within its own time limit.

---

## Design choices

**Our own small rule engine instead of a library.** We looked at json-rules-engine, JsonLogic, Google CEL and
DMN. The bank's rule language differs from all of them exactly where it is graded. A missing fact makes every
comparison false, even "not equal", and a surrounding "not" then makes it true. True is never equal to the
number 1. Text matching ignores case and Unicode form on both sides. And nothing ever raises an error. Bending a
library to do this takes more code, with more risk, than the 60 lines we wrote.

**The model translates, the code decides.** The model is only used to turn text into a JSON rule. Every balance,
hold, freeze and decision is ordinary Python and gives the same answer every time.

**Never fail a whole ruleset.** If one rule cannot be translated, only that rule is skipped. The others still work.

**Opus 5.5 first, Haiku 5.5 as backup.** We measured all three current models on the same 18 test rules:

| Model | Correct | Typical call | Slowest of 40 at once |
|---|---|---|---|
| Claude Opus 5.5 | 18 of 18 | about 1.7 s | about 7.2 s |
| Claude Sonnet 5.5 | 17 of 18 (same decisions) | about 1.1 s | not measured |
| Claude Haiku 5.5 | 17 of 18 (same decisions) | about 1.0 s | about 4.8 s |

Opus is the most accurate, so it goes first. If it has not answered within 4 seconds, Haiku is asked too and the
first answer that passes the checks wins. The service also warms up both models when it starts, which removes a
cold start of about 6 seconds from the first night.

**Combining rules.** As the organizers clarified: when several rules match, the strictest decision wins (DECLINE,
then HOLD, then APPROVE), and `reason_codes` lists only the reasons of the matched rules that gave that winning
decision, in the order they were checked. `matched_rules` still lists every rule that matched.

---

## Tricky cases we handle

**Ordering and duplicates**
* Events that arrive out of order are put back in order.
* A duplicate gets exactly the first answer again, even if the rules changed since.
* The same sequence number with different content gets `409 PAYLOAD_MISMATCH`.
* A missing event is given up after the gap timeout, and a late copy gets `409 STALE_SEQ`.
* An invalid event (400) does not use up its sequence number.

**Validation**
* A body that is not a JSON object, not valid UTF-8, or uses `NaN` gets `MALFORMED_JSON`.
* A field set to `null` counts as missing.
* Amounts must be positive whole numbers: `0`, `10.5`, `"10"` and `true` are all invalid.
* Timestamps must be real dates in Bangladesh time (`+06:00`), and `received_at` can never be earlier than `ts`.
* The optional memo may be absent or null, and unknown extra fields are ignored.

**Facts and features**
* A rule can only read facts from the official keyword table. Anything else, such as a "risk score", counts as missing.
* A count over a window is 0 when nothing happened. A largest-amount or minutes-since fact is missing instead.
* A feature whose key the event does not have (for example a card count on a transfer) is missing, not 0.
* Time windows include both ends.
* Only the facts read by enabled rules are reported.

**Money**
* Money coming in is credited even to a frozen account.
* Analyst capacity is counted per Dhaka clock hour, and is not given back when a hold is resolved.
* A FRAUD verdict on a transfer marks its payee as a confirmed fraudster for the rest of the night.

---

## Run it locally

```bash
pip install -r requirements.txt
echo "ANTHROPIC_API_KEY=sk-ant-..." > .env
uvicorn app.main:app --port 8000 --workers 1
```

## Test it

```bash
python -m pytest -q tests/                                    # 21 spec tests, no API key needed
python -m tests.replay tests/Night_Watch_Night_0.json --seed    # official practice night, offline
python -m tests.compile_eval --no-cache                       # rule translation accuracy, uses the API
python -m tests.load_test --url http://localhost:8000         # several nights at once
```

## Deploy

Any Linux server with Docker works. The included `deploy.sh` installs Docker, builds the image, and puts Caddy in
front for a free HTTPS certificate. Without a domain it uses `<server-ip>.sslip.io`.

```bash
git clone https://github.com/paraffinic0doomer/ruet-hackathon.git && cd ruet-hackathon
nano .env        # ANTHROPIC_API_KEY=sk-ant-...
./deploy.sh      # prints the HTTPS base URL when ready
```

Keep exactly one app process: each night's state lives in memory.

## Settings

All settings are environment variables, usually placed in `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | none | Key for the Claude API |
| `NW_MODEL` | `claude-opus-5-5` | Main translation model |
| `NW_HEDGE_MODEL` | `claude-haiku-5-5` | Backup model, empty to turn off |
| `NW_HEDGE_AFTER` | `4.0` | Seconds before the backup model is asked |
| `NW_EFFORT` | `low` | How long the model thinks |
| `NW_START_WAIT` | `5.5` | Longest a night's first reply waits for its rules to compile |
| `NW_REQUEST_BUDGET` | `6.5` | Every reply is sent within this many seconds |
| `NW_GAP_SLACK` | `2.0` | Network tolerance in seconds added to `gap_timeout_ms` |
| `NW_COMBINE` | `severity` | How matched rules combine: `severity` or `first` |
| `GROQ_API_KEY` | none | Optional alternative provider |

## More detail

* [docs/PRD.md](docs/PRD.md): design notes and scoring plan
* [docs/spec/](docs/spec/): the problem statement and rule language, as text

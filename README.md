# Night Watch — Byte City Bank Real-Time Fraud Rule Engine

Single-process, in-memory, async Python 3.12 + FastAPI service built for **BYTE CITY AI Hackathon (RUET CSE Fest 2K27 — Mission 01: Night Watch)**.

## Architecture

- **`app/main.py`** — Exposes `GET /health` (`{"status":"ok"}`) and `POST /decide`. Reads the raw request body directly (no Pydantic request models) and guarantees no unhandled 500s or FastAPI 422s.
- **`app/validation.py`** — Strict hand-rolled validator matching Problem Statement §7 & §8.4 (`MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`). Rejects `bool` for integer fields, floats, and non-positive amounts; enforces `counterparty.first_seen` key presence (nullable) and optional `memo`.
- **`app/session.py`** — Isolated per-`session_id` sequencer, canonical-JSON idempotency cache, out-of-order buffer, and gap-timeout timer measured from the oldest waiting event's arrival. Processing runs inside a session-owned `asyncio.Task` (never inside the HTTP request coroutine), so client disconnects never stall a session. Eagerly begins compiling `RULES_UPDATE` rulesets upon arrival even while buffered.
- **`app/pipeline.py`** — Implements Problem Statement §10 in exact order: (1) money-in credit (even into frozen accounts), (2) frozen check, (3) funds check, (4) rule engine, (5) per-calendar-date Dhaka hourly hold capacity, (6) freeze action, (7) apply & store. Handles `ANALYST_VERDICT` hold release/capture, `INTERNAL` transfer receiver crediting, and `counterparty.confirmed_fraud` tracking.
- **`app/features.py`** — Declarative specification table for all 49 `f.*` features, 8 built-in facts, and 36 `event.*` fields from Rule Language §2, with exact inclusive `[ts - W, ts]` windows, floored minutes, strict type-aware distinct counts, and per-feature current-event inclusion rules.
- **`app/evaluator.py`** — Evaluates enabled rules in `(priority, id)` order with strict JSON typing (`True != 1`, `"7000" != 7000`), Unicode NFC + lowercase `contains_any`, `stop` handling, full reportable-fact collection across all enabled rules, and isolated `combine()` logic.
- **`app/compiler.py`** — Compiles natural-English rules on `SESSION_START` and `RULES_UPDATE` via the async Gemini API (`google-genai`, default `GEMINI_MODEL=gemini-3.8-flash`, `temperature=0.0`, `thinking_level=LOW`, JSON output). Includes verbatim §1.7 conventions, the full §2 keyword table, Night 0 R-2 + edge-case few-shots, SHA-256 caching, bounded concurrency, 429 exponential backoff, strict AST + literal/number validation, 1 automatic retry with error feedback, and a 6-second total budget.

## Assumptions & Ambiguities Resolved

1. **Combining multiple matched rules (`app/evaluator.py:combine`)**: Not explicitly specified in the PDFs. Isolated in `combine()`: highest severity wins (`DECLINE > HOLD > APPROVE`); `reason_codes` collects matched rule reasons in evaluation order, de-duplicated, dropping `"NONE"` (falling back to `["NONE"]` if empty); `freeze` is applied iff final decision is `DECLINE` and any matched `DECLINE` rule has `freeze=True` (per §10.2 step 6).
2. **Validation precedence**: Runs strictly on arrival before buffering or consuming a `seq`, in order: JSON syntax -> envelope -> `UNKNOWN_TYPE` -> type-specific fields -> `UNKNOWN_SESSION` -> `UNKNOWN_ACCOUNT`.
3. **Held `INTERNAL` transfer to a frozen receiver**: On `ANALYST_VERDICT` `LEGIT`, credits the receiving account even if frozen, following §10.1 ("Money coming in is always credited, even into a frozen account").
4. **Unknown / `undefined.*` facts in response `facts`**: Omitted from response `facts` (Problem Statement §8.2: "Names that are not in the keyword table are not graded: echo them as null or leave them out").
5. **Disabled rules during compilation**: Skipped from LLM calls (Rule Language §1.2: `enabled: false` is skipped completely, and its facts are never echoed).

## Local Run & Tests

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Run unit & integration tests (offline)
pytest -v

# Run live Gemini compiler test too
export GEMINI_API_KEY="your-key-here"
export GEMINI_MODEL="gemini-3.8-flash"
pytest -v

# Start the server locally (strictly 1 worker!)
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

## Deploy to an Always-On Single-Instance HTTPS Host

> **CRITICAL:** All session state lives in memory. You MUST run **exactly 1 instance and 1 Uvicorn worker**, and keep it up with no sleep/restart until **12 December 2026, 10:00 PM BST**.

### Option A: Google Cloud Run (Recommended — reliable, fast, HTTPS included)
```bash
gcloud run deploy night-watch \
  --source . \
  --region asia-southeast1 \
  --min-instances 1 \
  --max-instances 1 \
  --concurrency 100 \
  --cpu 1 \
  --memory 1Gi \
  --no-cpu-throttling \
  --allow-unauthenticated \
  --set-env-vars "GEMINI_API_KEY=YOUR_KEY,GEMINI_MODEL=gemini-3.8-flash"
```

### Option B: Fly.io (`auto_stop_machines = "off"`, `min_machines_running = 1`)
```bash
fly launch --no-deploy --region sin
fly secrets set GEMINI_API_KEY="YOUR_KEY" GEMINI_MODEL="gemini-3.8-flash"
fly scale count 1
fly deploy
```
Ensure `fly.toml` has `auto_stop_machines = "off"` and `min_machines_running = 1`.

### Option C: Render / Railway (Free-tier keep-alive note)
- Set **1 replica/instance** and environment variables `GEMINI_API_KEY` and `GEMINI_MODEL=gemini-3.8-flash`.
- **Warning:** Render free tier sleeps after 15 minutes of inactivity and wipes in-memory state on spin-down. If using Render free tier, set up an external cron (e.g., cron-job.org or UptimeRobot) pinging `GET https://<your-host>/health` every **5 minutes** until 12 December 10:00 PM BST. Cloud Run (`--min-instances 1 --max-instances 1 --no-cpu-throttling`) or Fly.io (`auto_stop_machines = "off"`) does not sleep.

## Smoke Test Against Deployed HTTPS URL

```bash
python3 smoke_test.py https://your-deployed-url.example.com
```

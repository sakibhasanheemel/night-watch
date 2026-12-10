# Night Watch — Byte City Bank Real-Time Fraud Rule Engine

Single-process, in-memory, async Python 3.12 + FastAPI service built for **BYTE CITY AI Hackathon (RUET CSE Fest 2K27 — Mission 01: Night Watch)**. Runs 100% offline with **zero external API keys** and sub-millisecond rule compilation.

## Architecture

- **`app/main.py`** — Exposes `GET /health` (`{"status":"ok"}`) and `POST /decide`. Reads the raw request body directly (no Pydantic request models) and guarantees no unhandled 500s or FastAPI 422s.
- **`app/validation.py`** — Strict hand-rolled validator matching Problem Statement §7 & §8.4 (`MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`).
- **`app/session.py`** — Isolated per-`session_id` sequencer, canonical-JSON idempotency cache, out-of-order buffer, and gap-timeout timer measured from the oldest waiting event's arrival. Runs inside a session-owned `asyncio.Task` so client disconnects never stall a session.
- **`app/pipeline.py`** — Implements Problem Statement §10 in exact order: money-in credit (even into frozen accounts), frozen check, funds check, rule engine, per-date Dhaka hourly hold capacity, freeze action, apply & store, plus `ANALYST_VERDICT` handling.
- **`app/features.py`** — Declarative specification table for all 49 `f.*` features, 8 built-in facts, and 36 `event.*` fields from Rule Language §2.
- **`app/evaluator.py`** — Strict JSON type-safe evaluator (`True != 1`, `"7000" != 7000`), Unicode NFC + lowercase `contains_any`, `(priority, id)` ordering, `stop` handling, full reportable-fact collection, and isolated `combine()`.
- **`app/parser.py` & `app/compiler.py`** — Deterministic Rule Language §1.7 parser + AST/literal/number validator with SHA-256 caching. Zero external API calls, zero token limits, zero API keys required.

## Assumptions & Ambiguities Resolved

1. **Combining multiple matched rules (`app/evaluator.py:combine`)**: Not explicitly specified in the PDFs. Isolated in `combine()`: highest severity wins (`DECLINE > HOLD > APPROVE`); `reason_codes` collects matched rule reasons in evaluation order, de-duplicated, dropping `"NONE"` (falling back to `["NONE"]` if empty); `freeze` is applied iff final decision is `DECLINE` and any matched `DECLINE` rule has `freeze=True` (§10.2 step 6).
2. **Validation precedence**: Runs strictly on arrival before buffering or consuming a `seq`: `MALFORMED_JSON` -> envelope -> `UNKNOWN_TYPE` -> type fields -> `UNKNOWN_SESSION` -> `UNKNOWN_ACCOUNT`.
3. **Held `INTERNAL` transfer to a frozen receiver**: On `ANALYST_VERDICT` `LEGIT`, credits the receiver even if frozen (§10.1).
4. **Unknown / `undefined.*` facts in response `facts`**: Omitted from response `facts` (§8.2).
5. **Disabled rules during compilation**: Skipped (§1.2 & §8.2).

## Local Run & Tests

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest -v
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

## Deploy on Render (Zero Environment Variables Needed)

1. Push this repo to GitHub.
2. In Render Dashboard -> **New +** -> **Blueprint** -> select your repo -> **Apply**.
   `render.yaml` deploys 1 Docker instance in Singapore with `--workers 1` and health check `/health`.
3. **Keep-Alive (Render Free Tier):** Set up a free monitor on [cron-job.org](https://cron-job.org/) or [UptimeRobot](https://uptimerobot.com/) pinging `GET https://<your-service>.onrender.com/health` every **5 minutes** until **12 December 2026, 10:00 PM BST**.
4. Turn **Auto-Deploy: Off** in Render Settings after your final test so nothing redeploys after 10:00 PM.

## Smoke Test Against Live Render URL

```bash
python3 smoke_test.py https://<your-service>.onrender.com
```

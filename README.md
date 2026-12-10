# Night Watch — real-time fraud rule engine

Byte City AI Hackathon (RUET CSE Fest 2K27), Mission 01.

One HTTP service:

- `GET /health` → `{"status":"ok"}`
- `POST /decide` → one event in, one exact decision out (synchronously)

## How it works

| Part | File | What it does |
|---|---|---|
| Validation | `app/validate.py` | Envelope and per-type checks; `400` codes (`MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`). Strict JSON types (a boolean is never a number). |
| Ordering | `app/session.py` | Per-session reorder buffer. An event waits until every earlier seq is processed; a missing seq is given up after `gap_timeout_ms`, and its late copy gets `409 STALE_SEQ`. Duplicates get the stored response; a changed payload gets `409 PAYLOAD_MISMATCH`. |
| Bank pipeline | `app/pipeline.py` | Money in → frozen → funds → rule engine → hourly hold capacity → freeze → apply. Holds reserve money; analyst verdicts release or capture it; INTERNAL transfers credit the receiving account. |
| Facts & features | `app/features.py` | Every built-in fact and feature of the keyword table, over the night's history (inclusive windows, key matching, missing values). |
| Rule compiler | `app/rules/compiler.py`, `app/rules/prompt.py` | Turns each spoken English rule into a condition tree with Claude (`claude-sonnet-5-5`). The outcome words are parsed deterministically, and the tree is validated against the keyword table with one retry. Results are cached by text. |
| Evaluator | `app/rules/evaluator.py` | Strict operators: missing/null/wrong type → false (except `is_missing`), priority then id order, stop rules. |

Concurrency: one process, one asyncio loop. Each night is processed strictly in seq order, so balances stay exact under a rush of simultaneous requests. State is in memory, so run a single always-on instance.

## Run locally

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=...        # needed to compile rule texts
uvicorn app.main:app --port 8000 --workers 1
python tests/replay.py ../Night_Watch_Night_0.json --fresh    # 7/7 deliveries match
python -m pytest -q tests                                       # engine tests (no API calls)
```

## Deploy (Railway)

The repo has a `Dockerfile` and `railway.json` (1 replica, health check `/health`, no sleeping).
Set the `ANTHROPIC_API_KEY` variable in the service, then generate a public domain.

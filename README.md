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
| Rule compiler | `app/rules/compiler.py`, `app/rules/prompt.py` | Turns each spoken English rule into a condition tree with an LLM: Cerebras, Groq or OpenRouter `gpt-oss-120b`, DeepSeek, or Claude `claude-sonnet-5-5`, whichever keys are set, falling back from one to the next. The outcome words are parsed deterministically, and the tree is validated against the keyword table with one retry. Results are cached by text. A slow ruleset never makes later events wait more than 6 s: rules still compiling then join as soon as they finish. |
| Evaluator | `app/rules/evaluator.py` | Strict operators: missing/null/wrong type → false (except `is_missing`), priority then id order, stop rules. |

Restart safety: every processed event and its answer are appended to a journal per night (`app/journal.py`, in `state/`). After a crash or restart the nights are rebuilt from the stored answers, so balances, holds, freezes, history and duplicate answers come back exactly. On Railway, attach a Volume (e.g. at `/data`) and set `NIGHTWATCH_STATE_DIR=/data` so this also survives redeploys.

Concurrency: one process, one asyncio loop. Each night is processed strictly in seq order, so balances stay exact under a rush of simultaneous requests. State is in memory, so run a single always-on instance.

## Run locally

```bash
python -m venv .venv
source .venv/Scripts/activate          # Windows Git Bash;  PowerShell: .venv\Scripts\Activate.ps1;  Linux/macOS: source .venv/bin/activate
pip install -r requirements-dev.txt    # runtime + pytest

cp .env.example .env                   # then put at least one API key in .env (never committed)
uvicorn app.main:app --port 8000 --workers 1

python tests/replay.py ../Night_Watch_Night_0.json --fresh   # 7/7 deliveries match
python -m pytest -q tests                                      # engine tests (no API calls)
```

Keys are read from the environment; `app/__init__.py` loads `.env` first if it exists. Real
environment variables (Railway Variables) take precedence over `.env`.

## Deploy (Railway)

The repo has a `Dockerfile` and `railway.json` (1 replica, health check `/health`, no sleeping).
Set at least one LLM key variable in the service, then generate a public domain.

| Variable | Meaning |
|---|---|
| `CEREBRAS_API_KEY` | Cerebras, model `gpt-oss-120b` (first choice when set; rules of a ruleset are compiled in one call) |
| `GROQ_API_KEY` | Groq, model `openai/gpt-oss-120b` |
| `OPENROUTER_API_KEY` | OpenRouter, model `openai/gpt-oss-120b` |
| `ANTHROPIC_API_KEY` | Claude `claude-sonnet-5-5` (fallback, or the only provider) |
| `DEEPSEEK_API_KEY` | DeepSeek `deepseek-chat` |
| `NIGHTWATCH_PROVIDER` | Optional: force which provider is tried first (`cerebras`, `groq`, `openrouter`, `anthropic`, `deepseek`) |

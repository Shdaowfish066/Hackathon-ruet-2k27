"""Crash/restart safety: an append-only journal per night.

After each event is processed its response is appended (one JSON line) to
STATE_DIR/<hash of session_id>.jsonl. On startup every journal is replayed: the bank state is
rebuilt from the STORED responses (never by re-deciding), so balances, holds, freezes, history
and duplicate answers come back exactly as they were.

On Railway, mount a Volume and set NIGHTWATCH_STATE_DIR to its path so journals also survive
redeploys; without a volume they survive process restarts inside the same container.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os

log = logging.getLogger("nightwatch.journal")

ROOT = os.path.join(os.path.dirname(__file__), "..")
STATE_DIR = os.environ.get("NIGHTWATCH_STATE_DIR", os.path.join(ROOT, "state"))
ENABLED = os.environ.get("NIGHTWATCH_JOURNAL", "1") == "1"


def _path(session_id: str) -> str:
    return os.path.join(STATE_DIR, hashlib.sha1(session_id.encode("utf-8")).hexdigest() + ".jsonl")


def append(session_id: str, record: dict) -> None:
    if not ENABLED:
        return
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        line = json.dumps({"sid": session_id, **record}, ensure_ascii=False, separators=(",", ":"))
        with open(_path(session_id), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
    except Exception:  # noqa: BLE001  journaling must never break answering
        log.exception("journal write failed for %s", session_id)


def remove(session_id: str) -> None:
    if not ENABLED:
        return
    try:
        os.remove(_path(session_id))
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        log.exception("journal remove failed for %s", session_id)


def load_all() -> dict:
    """session_id -> list of records in write order. A torn last line is ignored."""
    out: dict[str, list] = {}
    if not ENABLED or not os.path.isdir(STATE_DIR):
        return out
    for name in sorted(os.listdir(STATE_DIR)):
        if not name.endswith(".jsonl"):
            continue
        recs = []
        try:
            with open(os.path.join(STATE_DIR, name), encoding="utf-8") as fh:
                for line in fh:
                    try:
                        recs.append(json.loads(line))
                    except json.JSONDecodeError:
                        log.warning("journal %s: skipping a torn line", name)
        except Exception:  # noqa: BLE001
            log.exception("journal %s unreadable", name)
            continue
        if recs and recs[0].get("ev", {}).get("type") == "SESSION_START":
            out[recs[0]["sid"]] = recs
    return out

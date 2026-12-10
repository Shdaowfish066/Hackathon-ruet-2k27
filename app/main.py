"""Night Watch HTTP service: GET /health, POST /decide."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import journal
from .rules.compiler import Compiler
from .session import Session
from .validate import error_status, validate

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch")

app = FastAPI(title="Night Watch")
sessions: dict[str, Session] = {}
compiler: Compiler | None = None


def get_compiler() -> Compiler:
    global compiler
    if compiler is None:
        compiler = Compiler()
    return compiler


# Memory: drop a night 1 h after its SESSION_END, or after 6 h without any request.
ENDED_TTL_S = 3600
IDLE_TTL_S = 6 * 3600


def cleanup_sessions(now: float | None = None) -> int:
    now = time.monotonic() if now is None else now
    dead = [sid for sid, s in sessions.items()
            if not s.draining and not any(not sl.future.done() for sl in s.slots.values())
            and ((s.ended and now - s.last_activity > ENDED_TTL_S) or now - s.last_activity > IDLE_TTL_S)]
    for sid in dead:
        del sessions[sid]
        journal.remove(sid)
    if dead:
        log.info("cleaned up %d finished sessions (%d left)", len(dead), len(sessions))
    return len(dead)


async def _janitor():
    while True:
        await asyncio.sleep(300)
        try:
            cleanup_sessions()
        except Exception:  # noqa: BLE001
            log.exception("cleanup failed")


async def restore_sessions() -> int:
    """Bring back every night that was running before a restart."""
    n = 0
    for sid, records in journal.load_all().items():
        try:
            sessions[sid] = await Session.restore(sid, records, get_compiler())
            n += 1
        except Exception:  # noqa: BLE001
            log.exception("could not restore session %s", sid)
    if n:
        log.warning("restored %d session(s) from the journal", n)
    return n


@app.on_event("startup")
async def _start_janitor():
    await restore_sessions()
    asyncio.get_running_loop().create_task(_janitor())


def _err(code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=error_status(code))


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except Exception:  # noqa: BLE001
        return _err("MALFORMED_JSON")
    if not isinstance(ev, dict):
        return _err("MALFORMED_JSON")
    code = validate(ev, sessions)
    if code is not None:
        log.info("reject %s seq=%s type=%s: %s", ev.get("session_id"), ev.get("seq"), ev.get("type"), code)
        return _err(code)
    sid = ev["session_id"]
    sess = sessions.get(sid)
    if sess is None:  # validated: this is a SESSION_START
        sess = Session(sid, ev["config"], get_compiler())
        sessions[sid] = sess
    status, body = await sess.submit(ev)
    return JSONResponse(body, status_code=status)

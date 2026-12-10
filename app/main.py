"""Night Watch HTTP service: GET /health, POST /decide."""
from __future__ import annotations

import json
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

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

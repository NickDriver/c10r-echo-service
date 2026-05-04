"""
echo-service — v2 HTTP microservice for c10r.

Serves:
    GET  /health  → {"status": "ok", ...}
    POST /echo    → {"ok": true, "data": {"echoed": ...}}
    GET  /logs    → {"entries": [...], "nextCursor": ...}

If MS_ECHO_TOKEN is set, requests must include:
    Authorization: Bearer <MS_ECHO_TOKEN>
"""
from __future__ import annotations

import os
import socket
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

TOKEN = os.getenv("MS_ECHO_TOKEN")
HOSTNAME = socket.gethostname()
LOG_BUFFER_MAX = int(os.getenv("ECHO_LOG_BUFFER_MAX", "10000"))
DEFAULT_LOGS_LIMIT = int(os.getenv("ECHO_LOGS_DEFAULT_LIMIT", "100"))
LEVEL_PRIORITY = {"debug": 10, "info": 20, "warn": 30, "error": 40}

LogEntry = Dict[str, Any]
log_buffer: Deque[LogEntry] = deque(maxlen=LOG_BUFFER_MAX)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log(level: str, message: str, *, source: Optional[str] = None, fields: Optional[Dict[str, Any]] = None) -> None:
    entry: LogEntry = {"ts": _now_iso(), "level": level, "message": message}
    if source is not None:
        entry["source"] = source
    if fields:
        entry["fields"] = fields
    log_buffer.append(entry)


app = FastAPI(title="echo-service", version="2.1")


@app.on_event("startup")
def _on_startup() -> None:
    log("info", f"echo-service started on {HOSTNAME}", source="lifecycle", fields={
        "auth": "bearer" if TOKEN else "none",
        "log_buffer_max": LOG_BUFFER_MAX,
    })


def check_auth(authorization: Optional[str]) -> None:
    # Auth disabled when no token configured — permissive for local dev.
    if not TOKEN:
        return
    if authorization != f"Bearer {TOKEN}":
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/health")
def health(authorization: Optional[str] = Header(default=None)):
    check_auth(authorization)
    log("debug", "health probe", source="health")
    return {
        "status": "ok",
        "message": "echo-service alive",
        "details": {
            "hostname": HOSTNAME,
            "logBufferSize": len(log_buffer),
            "logBufferMax": LOG_BUFFER_MAX,
        },
    }


class EchoIn(BaseModel):
    text: str


@app.post("/echo")
def echo(body: EchoIn, authorization: Optional[str] = Header(default=None)):
    check_auth(authorization)
    started = time.perf_counter()
    response = {"ok": True, "data": {"echoed": body.text}}
    duration_ms = int((time.perf_counter() - started) * 1000)
    log(
        "info",
        f"echoed {len(body.text)} chars",
        source="echo",
        fields={"chars": len(body.text), "duration_ms": duration_ms},
    )
    return response


@app.get("/logs")
def logs(
    authorization: Optional[str] = Header(default=None),
    since: Optional[str] = Query(default=None, description="Lower bound (exclusive). ISO-8601."),
    until: Optional[str] = Query(default=None, description="Upper bound (exclusive). ISO-8601. Pass nextCursor here for older entries."),
    limit: int = Query(default=DEFAULT_LOGS_LIMIT, ge=1, le=1000),
    level: Optional[str] = Query(default=None, description="Minimum level: debug | info | warn | error."),
    q: Optional[str] = Query(default=None, description="Substring match on message (case-insensitive)."),
):
    check_auth(authorization)

    min_level = LEVEL_PRIORITY.get(level, 0) if level else 0
    needle = q.lower() if q else None

    # Snapshot the buffer once so iteration is consistent.
    snapshot = list(log_buffer)
    snapshot.reverse()  # newest first

    matched: List[LogEntry] = []
    for entry in snapshot:
        ts = entry["ts"]
        if since is not None and ts <= since:
            # since is exclusive lower bound — entries at or before are too old for this window
            continue
        if until is not None and ts >= until:
            # until is exclusive upper bound — entries at or after are newer than this window
            continue
        if min_level and LEVEL_PRIORITY.get(entry["level"], 0) < min_level:
            continue
        if needle and needle not in entry["message"].lower():
            continue
        matched.append(entry)
        if len(matched) >= limit:
            break

    next_cursor: Optional[str] = matched[-1]["ts"] if len(matched) >= limit else None
    return {"entries": matched, "nextCursor": next_cursor}

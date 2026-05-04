"""
echo-service — v2 HTTP microservice for c10r.

Serves:
    GET  /health  → {"status": "ok", ...}
    POST /echo    → {"ok": true, "data": {"echoed": ...}}
    GET  /logs    → {"entries": [...], "nextCursor": ...}

If MS_ECHO_TOKEN is set, requests must include:
    Authorization: Bearer <MS_ECHO_TOKEN>

Optional log push (protocol §3.5): if REDIS_URL is set, every log entry is
also XADDed to the stream `ms:logs:echo-service` so the c10r-side consumer
can drain it into its capped Mongo collection. The local in-memory ring
buffer is preserved either way so /logs (pull) still works.
"""
from __future__ import annotations

import json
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

REDIS_URL = os.getenv("REDIS_URL")
PUSH_STREAM = os.getenv("ECHO_LOG_PUSH_STREAM", "ms:logs:echo-service")
PUSH_MAXLEN = int(os.getenv("ECHO_LOG_PUSH_MAXLEN", "10000"))

LogEntry = Dict[str, Any]
log_buffer: Deque[LogEntry] = deque(maxlen=LOG_BUFFER_MAX)

# Redis client — lazily created on first use. None if REDIS_URL not set.
_redis_client: Any = None
_redis_failed_warned = False


def _get_redis() -> Any:
    global _redis_client
    if not REDIS_URL:
        return None
    if _redis_client is None:
        try:
            import redis as redis_lib  # imported lazily so missing dep doesn't crash boot
            _redis_client = redis_lib.from_url(REDIS_URL, decode_responses=True)
            _redis_client.ping()
        except Exception as exc:
            print(f"[echo-service] redis init failed: {exc}", flush=True)
            _redis_client = None
    return _redis_client


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _push_to_stream(entry: LogEntry) -> None:
    global _redis_failed_warned
    client = _get_redis()
    if client is None:
        return
    try:
        # Flat key/value pairs. fields is JSON-encoded if present.
        payload: Dict[str, str] = {
            "ts": entry["ts"],
            "level": entry["level"],
            "message": entry["message"],
        }
        if "source" in entry and entry["source"] is not None:
            payload["source"] = entry["source"]
        if "fields" in entry and entry["fields"]:
            payload["fields"] = json.dumps(entry["fields"], separators=(",", ":"))
        # MAXLEN ~ N (approximate trim) caps the stream at ~N entries — eviction
        # is FIFO, so older entries fall off as the cap is exceeded.
        client.xadd(PUSH_STREAM, payload, maxlen=PUSH_MAXLEN, approximate=True)
    except Exception as exc:
        if not _redis_failed_warned:
            print(f"[echo-service] redis xadd failed (further failures suppressed): {exc}", flush=True)
            _redis_failed_warned = True


def log(level: str, message: str, *, source: Optional[str] = None, fields: Optional[Dict[str, Any]] = None) -> None:
    entry: LogEntry = {"ts": _now_iso(), "level": level, "message": message}
    if source is not None:
        entry["source"] = source
    if fields:
        entry["fields"] = fields
    log_buffer.append(entry)
    _push_to_stream(entry)


app = FastAPI(title="echo-service", version="2.2")


@app.on_event("startup")
def _on_startup() -> None:
    log("info", f"echo-service started on {HOSTNAME}", source="lifecycle", fields={
        "auth": "bearer" if TOKEN else "none",
        "log_buffer_max": LOG_BUFFER_MAX,
        "logs_push": "enabled" if REDIS_URL else "disabled",
        "push_stream": PUSH_STREAM if REDIS_URL else None,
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

"""
echo-service — reference microservice for the c10r Provider registry.

This is the canonical example of the **new** c10r integration model. A service
is no longer listed in a source file (`config/microservices/services.ts`) — an
admin registers it as an `internal` Provider via the c10r admin panel, links a
single bearer Credential, and c10r discovers the rest from this service.

What this service exposes (inbound, c10r → MS, bearer-gated):
    GET  /health        → {"status": "ok", "message", "details"}        (liveness)
    POST /echo          → {"ok": true, "data": {"echoed": ...}}         (plain echo)
    POST /ai-echo       → echoes text after routing it through c10r's AI gateway
    GET  /logs          → {"entries": [...], "nextCursor": ...}          (pull, §3.4)
    GET  /capabilities  → {"slug", "version", "aiTasks": [...]}          (manifest)

What this service calls (outbound, MS → c10r, presenting the SAME bearer):
    POST {C10R_BASE_URL}/api/internal/ai/chat                            (AI gateway)
    POST {C10R_BASE_URL}/api/internal/microservices/<slug>/lifecycle     (§3.6)

Auth — single bearer, both directions. `MS_ECHO_TOKEN` is used to (1) validate
inbound calls from c10r AND (2) authenticate this service's calls back to c10r.
The old two-token split (separate inbound + AI tokens) is gone. If MS_ECHO_TOKEN
is unset the service runs open (local-dev convenience) and skips both checks.

Optional log push (§3.5): if REDIS_URL is set, every log entry is also XADDed to
`ms:logs:echo-service` so the c10r consumer can drain it for live-tail. The local
ring buffer is preserved either way so /logs (pull) still works.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

# --- Identity ---------------------------------------------------------------
# `SLUG` must match the slug the admin registered on the Provider doc — c10r
# rejects a /capabilities manifest whose slug differs, and routes lifecycle
# pushes by the URL slug. `SERVICE_VERSION` is display-only on the c10r side.
SLUG = os.getenv("ECHO_SLUG", "echo-service")
SERVICE_VERSION = os.getenv("ECHO_VERSION", "3.0")
HOSTNAME = socket.gethostname()

# --- Auth (single bearer, both directions) ----------------------------------
TOKEN = os.getenv("MS_ECHO_TOKEN")

# --- c10r callback target (MS → c10r) ---------------------------------------
# Base URL of the c10r app. Required for /ai-echo (AI gateway) and lifecycle
# notifications. When unset, those features degrade gracefully: /ai-echo returns
# 503 and lifecycle pushes are skipped — the rest of the service is unaffected.
C10R_BASE_URL = os.getenv("C10R_BASE_URL", "").rstrip("/")

# --- AI task this service calls through the gateway -------------------------
# The task id is kebab-case; the full task name on the wire is `${SLUG}:${id}`,
# e.g. `echo-service:ai-echo`. c10r discovers this from /capabilities and the
# admin maps it to a provider+model in /manage/settings/ai-task-routing.
AI_TASK_ID = os.getenv("ECHO_AI_TASK_ID", "ai-echo")
AI_DEFAULT_MODEL = os.getenv("ECHO_AI_DEFAULT_MODEL", "gpt-4o-mini")
DEFAULT_AI_INSTRUCTION = os.getenv(
    "ECHO_AI_INSTRUCTION",
    "Rephrase the user's text so it reads more polished and professional. "
    "Reply with ONLY the rephrased text — no preamble, no quotes.",
)

AI_TASKS: List[Dict[str, Any]] = [
    {
        "id": AI_TASK_ID,
        "label": "AI Echo",
        "description": "Rephrase the echoed text via an LLM, routed through c10r's internal AI gateway.",
        "shape": "chat",
        "defaultModel": AI_DEFAULT_MODEL,
    }
]

# --- Service-routing roles this MS fulfils ----------------------------------
# `provides` declares the c10r service-roles this instance can serve (kebab-case
# role ids from c10r's config/service-roles.ts). c10r pulls this from
# /capabilities and only routes a role to a provider whose manifest lists it.
# Source-code constant, baked into the image — never read from a request.
ECHO_PROVIDES: List[str] = [
    r.strip() for r in os.getenv("ECHO_PROVIDES", "echo").split(",") if r.strip()
]

# --- Self-reported capacity (Option B: c10r tracks this into queue concurrency)
# c10r reads details.capacity.maxConcurrent from /health and resizes the
# `provider:<role>` BullMQ queue's GLOBAL concurrency to match — so the c10r-side
# ceiling tracks this deployment's real capacity as it scales. This is the
# aggregate budget for THIS deployment (the MS owns its replica count; c10r must
# not infer it). Mutable at runtime via POST /test/capacity for tests/demos.
_runtime_max_concurrent: int = int(os.getenv("ECHO_MAX_CONCURRENT", "4"))

# Live in-flight accounting so a test can prove the queue's concurrency cap: the
# worker only fires `globalConcurrency` simultaneous calls, so the peak observed
# here can never exceed the cap c10r set from our reported capacity.
_inflight: int = 0
_peak_inflight: int = 0
_inflight_lock = asyncio.Lock()

# --- Logging / ring buffer --------------------------------------------------
LOG_BUFFER_MAX = int(os.getenv("ECHO_LOG_BUFFER_MAX", "10000"))
DEFAULT_LOGS_LIMIT = int(os.getenv("ECHO_LOGS_DEFAULT_LIMIT", "100"))
LEVEL_PRIORITY = {"debug": 10, "info": 20, "warn": 30, "error": 40}

REDIS_URL = os.getenv("REDIS_URL")
PUSH_STREAM = os.getenv("ECHO_LOG_PUSH_STREAM", f"ms:logs:{SLUG}")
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
            print(f"[{SLUG}] redis init failed: {exc}", flush=True)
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
            print(f"[{SLUG}] redis xadd failed (further failures suppressed): {exc}", flush=True)
            _redis_failed_warned = True


def log(level: str, message: str, *, source: Optional[str] = None, fields: Optional[Dict[str, Any]] = None) -> None:
    entry: LogEntry = {"ts": _now_iso(), "level": level, "message": message}
    if source is not None:
        entry["source"] = source
    if fields:
        entry["fields"] = fields
    log_buffer.append(entry)
    _push_to_stream(entry)


# --- MS → c10r helpers ------------------------------------------------------
def _c10r_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    # Same single bearer we validate on inbound calls — c10r matches it against
    # the Provider's linked Credential to identify this service as the caller.
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    return headers


async def _notify_lifecycle(event: str, reason: Optional[str] = None) -> None:
    """Best-effort lifecycle push (§3.6). Never raises — a failed notify must
    not block startup or shutdown; the probe loop still reconciles state."""
    if not C10R_BASE_URL:
        return
    url = f"{C10R_BASE_URL}/api/internal/microservices/{SLUG}/lifecycle"
    payload: Dict[str, Any] = {"event": event}
    if reason:
        payload["reason"] = reason
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.post(url, json=payload, headers=_c10r_headers())
        if resp.status_code >= 400:
            print(
                f"[{SLUG}] lifecycle '{event}' rejected: HTTP {resp.status_code} {resp.text}",
                flush=True,
            )
    except Exception as exc:
        print(f"[{SLUG}] lifecycle '{event}' notify failed (ignored): {exc}", flush=True)


async def _call_ai_gateway(text: str, instruction: str) -> str:
    """Route a chat completion through c10r's internal AI gateway and return the
    assistant's text. The gateway is OpenAI-compatible: the MS never holds an AI
    provider key — c10r owns routing, the key, and per-caller cost attribution."""
    if not C10R_BASE_URL:
        raise HTTPException(status_code=503, detail="ai gateway not configured (set C10R_BASE_URL)")

    url = f"{C10R_BASE_URL}/api/internal/ai/chat"
    payload = {
        # Full task name = `${SLUG}:${AI_TASK_ID}`. Must be routed in the c10r
        # AI Task Routing UI (admin maps it to a provider+model) or the gateway
        # responds task_not_routed.
        "task": f"{SLUG}:{AI_TASK_ID}",
        "messages": [
            {"role": "system", "content": instruction},
            {"role": "user", "content": text},
        ],
        # `model` is intentionally omitted — internal routing is admin-authoritative.
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, json=payload, headers=_c10r_headers())
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"ai gateway transport error: {exc}") from exc

    if resp.status_code >= 400:
        # Surface the gateway's structured error ({error, message}) verbatim.
        raise HTTPException(
            status_code=502,
            detail=f"ai gateway returned HTTP {resp.status_code}: {resp.text}",
        )

    try:
        data = resp.json()
        return data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HTTPException(status_code=502, detail="ai gateway returned an unexpected response shape") from exc


# --- App lifespan: lifecycle notifications on boot + graceful shutdown -------
@asynccontextmanager
async def lifespan(_app: FastAPI):
    log(
        "info",
        f"{SLUG} started on {HOSTNAME}",
        source="lifecycle",
        fields={
            "version": SERVICE_VERSION,
            "auth": "bearer" if TOKEN else "none",
            "c10r": C10R_BASE_URL or "not-configured",
            "logs_push": "enabled" if REDIS_URL else "disabled",
            "push_stream": PUSH_STREAM if REDIS_URL else None,
        },
    )
    # Tell c10r we're up so the registry pill flips to `running` immediately
    # instead of waiting for the next probe tick.
    await _notify_lifecycle("starting", reason=f"booted on {HOSTNAME}")
    try:
        yield
    finally:
        log("info", f"{SLUG} shutting down", source="lifecycle")
        # Flip the pill to `down` immediately rather than waiting out
        # downAfterSeconds. Best-effort — uvicorn's SIGTERM triggers this; a
        # SIGKILL skips it and the probe loop's timeout is the floor.
        await _notify_lifecycle("shutdown", reason="SIGTERM")


app = FastAPI(title=SLUG, version=SERVICE_VERSION, lifespan=lifespan)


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
        "message": f"{SLUG} alive",
        "details": {
            "hostname": HOSTNAME,
            "version": SERVICE_VERSION,
            "provides": ECHO_PROVIDES,
            # c10r reads capacity.maxConcurrent and sizes the provider queue's
            # global concurrency to it. inflight/observedPeakConcurrent are live
            # telemetry so a test can confirm the cap is actually enforced.
            "capacity": {"maxConcurrent": _runtime_max_concurrent},
            "inflight": _inflight,
            "observedPeakConcurrent": _peak_inflight,
            "aiGateway": "configured" if C10R_BASE_URL else "not-configured",
            "aiTasks": [t["id"] for t in AI_TASKS],
            "logBufferSize": len(log_buffer),
            "logBufferMax": LOG_BUFFER_MAX,
            "logsPush": "enabled" if REDIS_URL else "disabled",
        },
    }


@app.get("/capabilities")
def capabilities(authorization: Optional[str] = Header(default=None)):
    """Self-description manifest pulled by c10r's capability-discovery loop.

    The manifest is authoritative: a successful pull overwrites the Provider's
    `aiTasks` wholesale, so each task here becomes a routable row in the c10r AI
    Task Routing UI. `slug` MUST match the registered Provider slug.
    """
    check_auth(authorization)
    log("debug", "capabilities probe", source="capabilities")
    return {
        "slug": SLUG,
        "version": SERVICE_VERSION,
        "provides": ECHO_PROVIDES,
        "aiTasks": AI_TASKS,
    }


class EchoIn(BaseModel):
    text: str
    # Optional artificial hold (ms). Lets a test overlap many in-flight calls so
    # the queue's concurrency cap becomes observable via observedPeakConcurrent.
    delay_ms: Optional[int] = None


@app.post("/echo")
async def echo(body: EchoIn, authorization: Optional[str] = Header(default=None)):
    check_auth(authorization)
    global _inflight, _peak_inflight
    started = time.perf_counter()

    # Enter: bump live in-flight + high-water mark under the lock.
    async with _inflight_lock:
        _inflight += 1
        if _inflight > _peak_inflight:
            _peak_inflight = _inflight
    try:
        if body.delay_ms and body.delay_ms > 0:
            await asyncio.sleep(min(body.delay_ms, 60_000) / 1000)
        response = {"ok": True, "data": {"echoed": body.text}}
    finally:
        async with _inflight_lock:
            _inflight -= 1

    duration_ms = int((time.perf_counter() - started) * 1000)
    log(
        "info",
        f"echoed {len(body.text)} chars",
        source="echo",
        fields={"chars": len(body.text), "duration_ms": duration_ms, "peak": _peak_inflight},
    )
    return response


# --- Test/demo helpers ------------------------------------------------------
# These exist so e2e tests can (1) flip the self-reported capacity at runtime and
# watch c10r re-track the queue's global concurrency without a container rebuild,
# (2) reset the in-flight high-water mark between concurrency assertions, and
# (3) read the observed peak to prove the queue's concurrency cap is enforced.
# This is a reference service — a real MS would derive capacity from its own
# deployment, not expose a setter. The `/test/*` hooks are INTENTIONALLY
# unauthenticated so e2e tests can drive them without the bearer; never ship a
# pattern like this on a real service.
class CapacityIn(BaseModel):
    maxConcurrent: int


@app.post("/test/capacity")
def set_capacity(body: CapacityIn):
    global _runtime_max_concurrent
    if body.maxConcurrent < 0:
        raise HTTPException(status_code=422, detail="maxConcurrent must be >= 0")
    _runtime_max_concurrent = body.maxConcurrent
    log("info", f"capacity set to {body.maxConcurrent}", source="test")
    return {"ok": True, "capacity": {"maxConcurrent": _runtime_max_concurrent}}


@app.post("/test/reset-peak")
def reset_peak():
    global _peak_inflight
    _peak_inflight = _inflight
    return {"ok": True, "observedPeakConcurrent": _peak_inflight, "inflight": _inflight}


@app.get("/test/peak")
def get_peak():
    return {"observedPeakConcurrent": _peak_inflight, "inflight": _inflight,
            "capacity": {"maxConcurrent": _runtime_max_concurrent}}


class AiEchoIn(BaseModel):
    text: str
    # Optional override of the system instruction; falls back to the default.
    instruction: Optional[str] = None


@app.post("/ai-echo")
async def ai_echo(body: AiEchoIn, authorization: Optional[str] = Header(default=None)):
    """Echo, but round-tripped through an LLM via c10r's AI gateway.

    Demonstrates the full new-integration loop: this service self-declares the
    `ai-echo` task in /capabilities, c10r discovers it, the admin routes it to a
    model, and this endpoint calls it back using the single shared bearer.
    """
    check_auth(authorization)
    instruction = body.instruction or DEFAULT_AI_INSTRUCTION
    started = time.perf_counter()
    try:
        transformed = await _call_ai_gateway(body.text, instruction)
    except HTTPException as exc:
        log(
            "error",
            f"ai-echo failed: {exc.detail}",
            source="ai-echo",
            fields={"chars": len(body.text), "task": f"{SLUG}:{AI_TASK_ID}"},
        )
        raise
    duration_ms = int((time.perf_counter() - started) * 1000)
    log(
        "info",
        f"ai-echoed {len(body.text)} chars",
        source="ai-echo",
        fields={"chars": len(body.text), "duration_ms": duration_ms, "task": f"{SLUG}:{AI_TASK_ID}"},
    )
    return {"ok": True, "data": {"original": body.text, "echoed": transformed}}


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

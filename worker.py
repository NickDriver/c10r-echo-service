"""
echo-service — c10r Microservice Registry pilot worker.

Implements Developer Protocol v2.0. Single jobType `echo` — returns the input
payload verbatim as the result. Used to validate the registry and worker
protocol end-to-end before real services are onboarded.

Env:
    C10R_API_BASE_URL   required — e.g. http://host.docker.internal:3000/api/workers/<serviceId>
    C10R_WORKER_TOKEN   required — wtk_live_... from registration
    WORKER_ID           optional — default: hostname-pid
    HEARTBEAT_SECONDS   optional — default: 30
    MAX_WAIT_SECONDS    optional — default: 30 (long-poll window)
    LOG_LEVEL           optional — default: INFO
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import sys
import time
from pathlib import Path

import httpx

API_BASE = os.environ["C10R_API_BASE_URL"].rstrip("/")
TOKEN = os.environ["C10R_WORKER_TOKEN"]
WORKER_ID = os.getenv("WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}"
HEARTBEAT_SECONDS = int(os.getenv("HEARTBEAT_SECONDS", "30"))
MAX_WAIT_SECONDS = int(os.getenv("MAX_WAIT_SECONDS", "30"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
HEALTH_FILE = Path(os.getenv("HEALTH_FILE", "/tmp/echo-service.alive"))

START_TIME = time.time()

# JSON-line logger to stdout — matches c10r observability conventions.
logger = logging.getLogger("echo-service")
logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))
_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(logging.Formatter("%(message)s"))
logger.addHandler(_handler)


def log(event: str, **extra: object) -> None:
    logger.info(
        json.dumps(
            {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "service": "echo-service",
                "worker_id": WORKER_ID,
                "event": event,
                **extra,
            }
        )
    )


HEADERS = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}

shutting_down = False
current_job: dict | None = None
metrics = {"jobs_processed": 0, "jobs_succeeded": 0, "jobs_failed": 0}


def touch_health() -> None:
    try:
        HEALTH_FILE.write_text(str(int(time.time())))
    except OSError:
        pass  # healthcheck will fail and Docker will restart — not fatal for logic


async def api_post(
    client: httpx.AsyncClient, path: str, payload: dict, timeout: float = 10.0
) -> tuple[int | None, dict | None]:
    try:
        r = await client.post(f"{API_BASE}{path}", json=payload, headers=HEADERS, timeout=timeout)
        body = r.json() if r.content else None
        return r.status_code, body
    except Exception as e:  # noqa: BLE001 — we log and return, caller decides
        log("api_error", path=path, error=str(e))
        return None, None


class PermanentError(Exception):
    """Raised for non-retryable failures (bad input, unknown jobType)."""


async def dispatch(job: dict) -> dict:
    job_type = job["jobType"]
    if job_type == "echo":
        return {
            "success": True,
            "echoed": job.get("data"),
            "workerId": WORKER_ID,
            "processedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    raise PermanentError(f"Unknown jobType: {job_type}")


async def worker_loop(client: httpx.AsyncClient) -> None:
    global current_job
    while not shutting_down:
        touch_health()
        status, job = await api_post(
            client,
            "/next-job",
            {"workerId": WORKER_ID, "maxWaitSeconds": MAX_WAIT_SECONDS},
            timeout=MAX_WAIT_SECONDS + 5,
        )
        if status == 204 or not job:
            continue
        if status == 401:
            log("auth_failed_exiting", status=status)
            # Unrecoverable: exit so the orchestrator surfaces it
            os._exit(2)
        if status != 200:
            log("next_job_unexpected_status", status=status, body=job)
            await asyncio.sleep(5)
            continue

        current_job = job
        lock_token = job["lockToken"]
        log("job_received", job_id=job["jobId"], job_type=job["jobType"], wsid=job.get("wsid"))

        try:
            result = await dispatch(job)
            await api_post(
                client,
                f"/jobs/{job['jobId']}/complete",
                {"lockToken": lock_token, "result": result},
            )
            metrics["jobs_succeeded"] += 1
            log("job_completed", job_id=job["jobId"])
        except PermanentError as e:
            await api_post(
                client,
                f"/jobs/{job['jobId']}/fail",
                {"lockToken": lock_token, "error": str(e), "retryable": False},
            )
            metrics["jobs_failed"] += 1
            log("job_failed_permanent", job_id=job["jobId"], error=str(e))
        except Exception as e:  # noqa: BLE001
            await api_post(
                client,
                f"/jobs/{job['jobId']}/fail",
                {"lockToken": lock_token, "error": str(e), "retryable": True},
            )
            metrics["jobs_failed"] += 1
            log("job_failed_transient", job_id=job["jobId"], error=str(e))
        finally:
            metrics["jobs_processed"] += 1
            current_job = None


async def heartbeat_loop(client: httpx.AsyncClient) -> None:
    while not shutting_down:
        payload = {
            "workerId": WORKER_ID,
            "hostname": socket.gethostname(),
            "status": "healthy",
            "uptime": int(time.time() - START_TIME),
            "currentJob": (
                {"jobId": current_job["jobId"], "jobType": current_job["jobType"]}
                if current_job
                else None
            ),
            "metrics": {
                "jobsProcessed": metrics["jobs_processed"],
                "jobsSucceeded": metrics["jobs_succeeded"],
                "jobsFailed": metrics["jobs_failed"],
            },
        }
        status, _ = await api_post(client, "/heartbeat", payload)
        if status and status >= 400:
            log("heartbeat_failed", status=status)
        await asyncio.sleep(HEARTBEAT_SECONDS)


async def graceful_shutdown(
    client: httpx.AsyncClient, reason: str, stop_event: asyncio.Event
) -> None:
    global shutting_down
    if shutting_down:
        return
    shutting_down = True
    log("shutdown_start", reason=reason, current_job=current_job and current_job.get("jobId"))

    await api_post(
        client,
        "/stopping",
        {
            "workerId": WORKER_ID,
            "reason": reason,
            "currentJobId": current_job["jobId"] if current_job else None,
        },
    )

    # Up to 25s for current job to finish (Docker stop_grace_period is 30s)
    for _ in range(25):
        if current_job is None:
            break
        await asyncio.sleep(1)

    await api_post(client, "/stopped", {"workerId": WORKER_ID})
    log("shutdown_complete")
    stop_event.set()


async def main() -> None:
    log("worker_starting", api_base=API_BASE, heartbeat_seconds=HEARTBEAT_SECONDS)
    touch_health()

    async with httpx.AsyncClient() as client:
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name)
            loop.add_signal_handler(
                sig,
                lambda s=sig_name: asyncio.create_task(
                    graceful_shutdown(client, s, stop_event)
                ),
            )

        worker_task = asyncio.create_task(worker_loop(client))
        heartbeat_task = asyncio.create_task(heartbeat_loop(client))

        await stop_event.wait()

        for task in (worker_task, heartbeat_task):
            task.cancel()
        await asyncio.gather(worker_task, heartbeat_task, return_exceptions=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    sys.exit(0)

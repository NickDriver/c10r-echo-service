# echo-service

Pilot microservice for the c10r Microservice Registry. Implements the
Developer Protocol v2.0 end-to-end: registration, worker token auth,
long-poll `next-job`, `complete`/`fail`, heartbeat, graceful `/stopping`
+ `/stopped` on SIGTERM.

**Single jobType: `echo`** — the handler returns the input `data` verbatim
as the result. No external dependencies, no side effects. Purpose is to
validate the registry and protocol before real services are onboarded.

---

## Register

1. Sign in to c10r as `super_admin`.
2. Open `/manage/microservices/new`.
3. Fill in:
   - **Display name:** `Echo Service`
   - **Slug:** `echo-service` (queue becomes `ms-echo-service-v1`)
   - **Hosted by:** `c10r`
   - **Job types (JSON):**
     ```json
     [
       {
         "name": "echo",
         "description": "Return input data verbatim",
         "concurrency": 1,
         "maxAttempts": 3
       }
     ]
     ```
4. Submit → **copy the worker token** (shown once).

---

## Run locally with Docker

```bash
cp .env.example .env
# Edit .env — paste C10R_API_BASE_URL (includes serviceId) and C10R_WORKER_TOKEN

docker compose up --build
```

The container connects to `host.docker.internal:3000` (the c10r dev
server running on the host) and starts long-polling for jobs.

Tail the logs:

```bash
docker compose logs -f echo-service
```

Each log line is a JSON object: `worker_starting`, `job_received`,
`job_completed`, `heartbeat_failed`, `shutdown_start`, etc.

---

## Test a job

From the c10r app (bash):

```bash
curl -s -X POST http://localhost:3000/api/ws/bodyandsons/microservices/<serviceId>/jobs \
  -H "Content-Type: application/json" \
  -H "Cookie: <your super_admin session cookie>" \
  -d '{"jobType":"echo","data":{"hello":"world"}}'
```

Then open `/manage/microservices/<serviceId>` → **Jobs** tab. The job
should move `waiting` → `active` → `completed` within a second. The
result row shows:

```json
{ "success": true, "echoed": { "hello": "world" }, "workerId": "...", "processedAt": "..." }
```

---

## Shutdown behavior

`docker compose stop` sends SIGTERM → worker posts `/stopping` → waits
up to 25s for any in-flight job → posts `/stopped` → exits 0.

`docker compose kill` sends SIGKILL (no shutdown). The registry's
staleness checker marks the service `degraded` after ~90s of missed
heartbeats and `down` after ~300s.

---

## Environment

| Var | Required | Default | Notes |
|---|---|---|---|
| `C10R_API_BASE_URL` | yes | — | Full URL including `/api/workers/<serviceId>` |
| `C10R_WORKER_TOKEN` | yes | — | `wtk_live_...` issued at registration |
| `WORKER_ID` | no | `hostname-pid` | Identifies this worker instance |
| `HEARTBEAT_SECONDS` | no | `30` | Heartbeat cadence |
| `MAX_WAIT_SECONDS` | no | `30` | Long-poll window on `/next-job` |
| `LOG_LEVEL` | no | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `HEALTH_FILE` | no | `/tmp/echo-service.alive` | File touched each loop; checked by `health.py` |

---

## Files

- `worker.py` — protocol-compliant worker (~180 lines)
- `health.py` — HEALTHCHECK script: exits 0 if heartbeat file < 90s old
- `Dockerfile` — python:3.11-slim, non-root user, STOPSIGNAL SIGTERM
- `docker-compose.yml` — local-dev compose with `host.docker.internal`
- `requirements.txt` — `httpx` only

---

## Protocol reference

Full spec: `~/work/kompot_plans/micro_regisrter_plans/microservice-developer-protocol.md`

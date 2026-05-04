# echo-service

Reference microservice for the [c10r Microservice Registry v2](https://github.com/kompotai/kompot.ai) protocol. Use it to verify the registry locally, or copy it as a starting template when you build a real service.

This is **not** production infrastructure. It exists to prove the `/health` + HTTP-call loop end to end and to give new developers something runnable to look at.

## What it does

- `GET /health` — returns `{"status": "ok", "message", "details"}` while the process is up
- `POST /echo` — returns the input text verbatim
- `GET /logs` — returns the in-memory ring buffer of recent log entries (protocol §3.4 — pull)
- **Optional Redis Streams push** (protocol §3.5) — when `REDIS_URL` is set, every log entry is also `XADD`ed to `ms:logs:echo-service` so the c10r consumer can ingest it for live-tail in admin UI
- Optional bearer-token auth controlled by `MS_ECHO_TOKEN`

Stack: FastAPI + Uvicorn. ~40 lines of Python. The choice of stack is deliberate — a real microservice can be written in any language; the registry contract is pure HTTP + JSON.

## Run locally

```bash
# Without auth (permissive — local dev only)
docker compose up --build

# With bearer-token auth (must match MS_ECHO_TOKEN on the c10r app side too)
MS_ECHO_TOKEN=dev-token docker compose up --build
```

Listens on `http://localhost:3100`.

## Smoke test

```bash
curl http://localhost:3100/health
# {"status":"ok","message":"echo-service alive","hostname":"..."}

curl -X POST http://localhost:3100/echo \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer dev-token' \
  -d '{"text":"hello"}'
# {"ok":true,"data":{"echoed":"hello"}}

curl 'http://localhost:3100/logs?level=info&limit=5'
# {"entries":[{"ts":"...","level":"info","message":"echoed 5 chars",...}], "nextCursor":null}
```

## /logs endpoint

Implements the protocol §3.4 contract.

| Query param | Type | Notes |
|---|---|---|
| `since` | ISO-8601 | Exclusive lower bound. Pass last seen timestamp to poll for newer entries. |
| `until` | ISO-8601 | Exclusive upper bound. **Pass `nextCursor` here for "Load older" pagination.** |
| `limit` | int 1–1000 | Default 100. |
| `level` | `debug` \| `info` \| `warn` \| `error` | Minimum level (priority filter). |
| `q` | string | Case-insensitive substring match on message. |

Response:

```json
{
  "entries": [
    {"ts": "2026-05-04T12:34:56.789Z", "level": "info", "message": "...", "source": "echo", "fields": {...}}
  ],
  "nextCursor": "2026-05-04T12:30:00.000Z"
}
```

`nextCursor` is the timestamp of the oldest entry in the page when there *might* be more older entries (i.e., `len(entries) == limit`). It's `null` when the page wasn't filled, indicating no more results.

The buffer is a `deque` capped at `ECHO_LOG_BUFFER_MAX` entries (default 10000). Entries are emitted on startup, on every `/echo` (info), and on every `/health` poll (debug — filterable).

## Optional: Redis Streams push (protocol §3.5)

When `REDIS_URL` is set, every log entry is also written to a Redis stream so the c10r consumer can drain it into its own capped Mongo collection and live-tail to admin UI without polling.

| Env var | Default | Notes |
|---|---|---|
| `REDIS_URL` | unset | Set to e.g. `redis://host.docker.internal:6379` to enable push. Local-only path skipped silently when unset. |
| `ECHO_LOG_PUSH_STREAM` | `ms:logs:echo-service` | Must match the `logs.push.stream` declared in the c10r catalog entry. |
| `ECHO_LOG_PUSH_MAXLEN` | `10000` | Approximate trim; oldest entries fall off when the stream is full. |

Compose maps `host.docker.internal:host-gateway` so the container can reach the host's Redis on Mac/Windows; on Linux it's also added to `extra_hosts`. Adjust `REDIS_URL` if your Redis lives elsewhere (e.g. inside another container on a shared network).

The pull endpoint (`/logs`) keeps working independently — push is additive. If Redis is unreachable, `XADD` failures are logged once and silently dropped; the in-memory ring buffer is unaffected.

## How the c10r app knows about this service

Registration is source-controlled, not a form. In the main c10r repo, `config/microservices/services.ts` has an entry:

```typescript
{
  slug: 'echo-service',
  name: 'Echo Service',
  baseUrl: process.env.ECHO_SERVICE_URL ?? 'http://localhost:3100',
  tokenEnvVar: 'MS_ECHO_TOKEN',
  http: { endpoints: [{ name: 'echo', method: 'POST', path: '/echo' }] },
  health: { /* thresholds */ },
},
```

The full developer protocol — field reference, HTTP contract, `getMicroserviceClient()` usage, local-dev flow — lives at [`config/microservices/README.md`](https://github.com/kompotai/kompot.ai/blob/master/config/microservices/README.md) in the main c10r repo.

## End-to-end loop on one machine

1. Start this service: `MS_ECHO_TOKEN=dev-token docker compose up --build`
2. In the c10r app (main repo), set `MS_ECHO_TOKEN=dev-token` in your `.env`/Doppler
3. `npm run dev` in the c10r app
4. Log in as a super-admin and open `http://localhost:3000/manage/microservices`
5. Status pill transitions from `unknown` → `running` within 10 s (the demo config polls fast)

## Stopping

```bash
docker compose down
```

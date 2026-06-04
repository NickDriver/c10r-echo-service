# echo-service

Reference microservice for the **c10r Provider registry**. Use it to validate the
integration locally, or copy it as the starting template for a real service.

This is **not** production infrastructure. It exists to prove the new integration
loop — register → discover → call — end to end, and to give new developers a
small, runnable example.

Stack: FastAPI + Uvicorn + httpx. The choice of stack is deliberate — a real
microservice can be written in any language; the contract is pure HTTP + JSON.

---

## What changed: the new integration model

The old model registered a service by appending an object to a source file
(`config/microservices/services.ts`) and used **two** bearer tokens (one for each
direction). That is gone. The new model:

| | Old way | New way (this repo) |
|---|---|---|
| **Registration** | Append to `services.ts`, open a PR, redeploy | Admin adds the service on the **Provider page** in the c10r admin panel (writes a DB row) |
| **Auth** | Two tokens — `tokenEnvVar` (in) + `aiTokenEnvVar` (out) | **One** bearer Credential, used in **both** directions |
| **Self-description** | None — capabilities hard-coded in the catalog | Service exposes **`GET /capabilities`**; c10r pulls it to auto-populate AI tasks |
| **AI access** | n/a | Service calls c10r's **AI gateway** with its single bearer; no AI keys on the MS |

`services.ts` still exists in the c10r repo but is historical (seed-only) — editing
it no longer affects running pods. **Don't touch it.** Registration is the admin
Provider page now.

---

## What it does

Inbound (c10r → echo-service, bearer-gated):

| Method · Path | Purpose |
|---|---|
| `GET /health` | Liveness. Returns `{status, message, details}`; `details` is rendered in the admin UI. |
| `GET /capabilities` | Self-description manifest — `{slug, version, aiTasks[]}`. c10r pulls it to discover routable AI tasks. |
| `POST /echo` | Plain echo — returns the input text verbatim. |
| `POST /ai-echo` | Echo round-tripped through an LLM via c10r's AI gateway. Demonstrates the MS → c10r AI call. |
| `GET /logs` | In-memory ring buffer of recent log entries (pull, protocol §3.4). |

Outbound (echo-service → c10r, presenting the **same** bearer):

| Target | Purpose |
|---|---|
| `POST {C10R_BASE_URL}/api/internal/ai/chat` | AI gateway — backs `/ai-echo`. |
| `POST {C10R_BASE_URL}/api/internal/microservices/<slug>/lifecycle` | Lifecycle notifications on boot / shutdown (§3.6). |

Plus optional **Redis Streams log push** (§3.5): when `REDIS_URL` is set, every log
entry is also `XADD`ed to `ms:logs:echo-service` for live-tail in admin UI.

---

## Auth: one bearer, both directions

`MS_ECHO_TOKEN` is the single shared secret:

- **c10r → echo-service** — c10r injects `Authorization: Bearer <MS_ECHO_TOKEN>` on
  every inbound call (`/health`, `/echo`, `/ai-echo`, `/logs`, `/capabilities`).
  This service rejects a mismatch with `401`.
- **echo-service → c10r** — this service presents the **same** token when calling
  the AI gateway and the lifecycle endpoint. c10r matches it against the Provider's
  linked Credential to identify the caller.

The admin registers this exact value as the Provider's bearer **Credential** in the
admin panel. Leave `MS_ECHO_TOKEN` unset/empty to run **open** (local-dev
convenience) — the service then skips the check in both directions.

---

## Run locally

```bash
# Open (no auth), no c10r callbacks — just the inbound endpoints
docker compose up --build

# With a bearer and a reachable c10r app (enables /ai-echo + lifecycle)
MS_ECHO_TOKEN=dev-token C10R_BASE_URL=http://host.docker.internal:3000 \
  docker compose up --build
```

Listens on `http://localhost:3100`. Config (all optional):

| Env var | Default | Notes |
|---|---|---|
| `MS_ECHO_TOKEN` | unset (open) | Single bearer, both directions. Must equal the Provider's bearer Credential. |
| `C10R_BASE_URL` | `http://host.docker.internal:3000` (compose) | c10r app base URL for `/ai-echo` + lifecycle. Empty → those degrade gracefully. |
| `ECHO_SLUG` | `echo-service` | Slug reported in `/capabilities` + used in the lifecycle URL, log stream, and AI task name. Must match the registered Provider slug. |
| `ECHO_NAME` | `echo-service` | Docker container name (per instance). |
| `ECHO_PORT` | `3100` | Host port to publish (in-container port is always 3100). |
| `ECHO_AI_DEFAULT_MODEL` | `gpt-4o-mini` | Hint only — pre-fills the routing UI; the admin's chain picks the real model. |
| `REDIS_URL` | unset | Set to enable §3.5 log push. Pull (`/logs`) works regardless. |
| `ECHO_LOG_PUSH_STREAM` | `ms:logs:<slug>` | Redis stream key; match the Provider's `logs.push.stream`. |

---

## Running multiple instances (echo1, echo2, echo3)

The service is slug-agnostic: `ECHO_SLUG` drives the `/capabilities` slug, the
lifecycle URL, the `ms:logs:<slug>` stream, and the `<slug>:ai-echo` task name. So
you can run several copies side by side, each registered as its **own** c10r
Provider with a distinct slug + token + host port.

Make one env file per instance (`.env.echo1`, `.env.echo2`, …):

```bash
# .env.echo1
ECHO_SLUG=echo1
ECHO_NAME=echo1
ECHO_PORT=3101
MS_ECHO_TOKEN=<unique-token-for-echo1>
C10R_BASE_URL=http://host.docker.internal:3000
```

Then build once and start each under its own compose project (`-p`):

```bash
docker compose build
docker compose --env-file .env.echo1 -p echo1 up -d   # http://localhost:3101
docker compose --env-file .env.echo2 -p echo2 up -d   # http://localhost:3102
docker compose --env-file .env.echo3 -p echo3 up -d   # http://localhost:3103
docker compose -p echo1 down                          # tear one down
```

Register three Providers in c10r — `echo1` → `http://localhost:3101`, etc. — each
with its instance's token as the bearer Credential. **Use a distinct token per
instance**: c10r identifies the calling MS (for the AI gateway and lifecycle) by
matching the bearer to a Provider's Credential, so a shared token would be
ambiguous. Per-instance env files are gitignored (`.env.*`, except `.env.example`).

---

## Smoke test

```bash
curl http://localhost:3100/health
# {"status":"ok","message":"echo-service alive","details":{...}}

curl -H 'Authorization: Bearer dev-token' http://localhost:3100/capabilities
# {"slug":"echo-service","version":"3.0","aiTasks":[{"id":"ai-echo","shape":"chat",...}]}

curl -X POST http://localhost:3100/echo \
  -H 'Content-Type: application/json' -H 'Authorization: Bearer dev-token' \
  -d '{"text":"hello"}'
# {"ok":true,"data":{"echoed":"hello"}}

# Requires C10R_BASE_URL set AND the `echo-service:ai-echo` task routed in c10r
curl -X POST http://localhost:3100/ai-echo \
  -H 'Content-Type: application/json' -H 'Authorization: Bearer dev-token' \
  -d '{"text":"yo whats up"}'
# {"ok":true,"data":{"original":"yo whats up","echoed":"Hello, how are you?"}}

curl -H 'Authorization: Bearer dev-token' 'http://localhost:3100/logs?level=info&limit=5'
# {"entries":[{"ts":"...","level":"info","message":"echoed 5 chars",...}],"nextCursor":null}
```

---

## `GET /capabilities` — self-description

Bearer-gated manifest that c10r's capability-discovery loop pulls (on Provider
create/update, and every ~10 min). The manifest is **authoritative**: a successful
pull overwrites the Provider's `aiTasks` wholesale, so each task here becomes a
routable row in **AI Task Routing**. `slug` MUST match the registered Provider slug
or c10r rejects the sync and leaves existing tasks untouched.

```json
{
  "slug": "echo-service",
  "version": "3.0",
  "aiTasks": [
    {
      "id": "ai-echo",
      "label": "AI Echo",
      "description": "Rephrase the echoed text via an LLM, routed through c10r's internal AI gateway.",
      "shape": "chat",
      "defaultModel": "gpt-4o-mini"
    }
  ]
}
```

`shape` is `chat` or `embedding` — c10r enforces it so a chat task can't be called
via `/embed` (and vice versa). `defaultModel`/`dims` are informational hints.

---

## `POST /ai-echo` — the AI gateway loop

`/ai-echo` echoes text after routing it through an LLM, demonstrating the complete
new-integration loop:

1. This service self-declares the `ai-echo` task in `/capabilities`.
2. c10r discovers it and surfaces it in **AI Task Routing**.
3. An admin maps `echo-service:ai-echo` to a provider + model.
4. `/ai-echo` calls `POST {C10R_BASE_URL}/api/internal/ai/chat` with
   `{ task: "echo-service:ai-echo", messages: [...] }` and the single bearer.

The gateway is OpenAI-compatible and returns the upstream chat-completion body
unmodified — this service reads `choices[0].message.content`. **No AI provider key
lives on the MS**: c10r owns routing, the key, failover, and per-caller cost
attribution. `model` is intentionally not sent — routing is admin-authoritative.

If `C10R_BASE_URL` is unset, `/ai-echo` returns `503`; if the task isn't routed yet,
the gateway's error is surfaced as a `502`. `/echo` (plain) always works regardless.

---

## Lifecycle notifications (§3.6)

So the registry pill reacts immediately instead of waiting out the probe-loop
timeouts, this service pushes lifecycle events to c10r (best-effort, never blocking):

- **on boot** → `{ "event": "starting" }` — flips the pill to `running` at once.
- **on graceful shutdown (SIGTERM)** → `{ "event": "shutdown", "reason": "SIGTERM" }`
  — flips to `down` immediately; the probe loop restores `running` on the next
  successful poll if it comes back.

Both go to `POST {C10R_BASE_URL}/api/internal/microservices/echo-service/lifecycle`
with the single bearer. A `SIGKILL` skips the shutdown push — there, the probe
loop's `downAfterSeconds` is the floor on detection latency.

---

## `GET /logs` — pull (§3.4)

| Query param | Type | Notes |
|---|---|---|
| `since` | ISO-8601 | Exclusive lower bound. Pass last seen timestamp to poll for newer entries. |
| `until` | ISO-8601 | Exclusive upper bound. **Pass `nextCursor` here for "Load older".** |
| `limit` | int 1–1000 | Default 100. |
| `level` | `debug \| info \| warn \| error` | Minimum level (priority filter). |
| `q` | string | Case-insensitive substring match on message. |

```json
{
  "entries": [
    {"ts": "2026-06-04T12:34:56.789Z", "level": "info", "message": "...", "source": "echo", "fields": {...}}
  ],
  "nextCursor": "2026-06-04T12:30:00.000Z"
}
```

`nextCursor` is the timestamp of the oldest entry in the page when more older
entries *might* exist (`len(entries) == limit`); `null` otherwise. The buffer is a
`deque` capped at `ECHO_LOG_BUFFER_MAX` (default 10000). Entries are emitted on
lifecycle events, every `/echo` + `/ai-echo` (info), and every `/health` (debug).

### Optional: Redis Streams push (§3.5)

When `REDIS_URL` is set, every log entry is also `XADD`ed to `ms:logs:echo-service`
so the c10r consumer can drain it into its own store and live-tail to admin UI
without polling. Pull keeps working independently — push is additive. If Redis is
unreachable, `XADD` failures are logged once and dropped; the ring buffer is
unaffected.

---

## How c10r registers this service

Registration is done by an admin in the c10r admin panel — **not** by editing a file.
Open `/manage/providers`, create a Provider, and fill in:

1. **Type** `internal`, **Name** "Echo Service", **slug** `echo-service`.
2. **Base URL** — where c10r reaches this service (e.g. `http://echo-service:3100`).
3. **Capabilities path** — `/capabilities` (the default).
4. **Bearer Credential** — create/link a Credential whose value equals this
   service's `MS_ECHO_TOKEN`. This is the single bearer used in both directions.
5. **HTTP endpoints** — `echo` (`POST /echo`) and `aiEcho` (`POST /ai-echo`).
6. **Logs** — pull `/logs` (+ push `ms:logs:echo-service` if you enabled Redis).
7. **Health policy** — thresholds (defaults `30 / 90 / 300 / 5000` are fine; tighten
   for a snappy demo).

On save, c10r polls `/health` and pulls `/capabilities` to auto-fill the AI tasks —
`echo-service:ai-echo` then appears in **AI Task Routing**, where you map it to a
model. New providers start `in-development`; promote to `production` when verified.

---

## End-to-end loop on one machine

1. Start this service: `MS_ECHO_TOKEN=dev-token C10R_BASE_URL=http://host.docker.internal:3000 docker compose up --build`
2. In c10r (`npm run dev`), log in as super-admin → `/manage/providers` → add the
   Provider above with a bearer Credential = `dev-token`.
3. The status pill goes `running` immediately (lifecycle `starting`), and the
   `echo-service:ai-echo` task shows up under AI Task Routing.
4. Route the task to any model, then `curl` `/ai-echo` and watch the round-trip.

## Stopping

```bash
docker compose down
```

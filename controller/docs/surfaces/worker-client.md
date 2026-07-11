# The worker client (surface ③ outbound)

The controller's south-bound calls into a per-env worker go through `WorkerClient` (`worker_client.py`).
The worker serves a small control API on a dedicated in-pod port (`44555` — high/reserved so it never
collides with a catalog or app port, D063), on the pod IP, and every request carries the per-env
control token as a bearer (D004 — see [auth.md](../architecture/auth.md)).

## What it's for, and what it isn't

The controller reaches the worker only for things that must happen **while the pod runs and return a
result** — the code-tunnel proxy, the sessions proxy, the project-command proxy, and a `/status`
read. It does **not** poll the worker for env state; that comes from the [watch](../state/watch.md),
keeping the control plane single-directional (D002). The proxy services (`tunnel.py`, `sessions.py`) follow one shape: resolve
the env's `(pod IP, control token)` off the event loop (the env must be `running`, else `409`; the
token is read back from the env Secret since the controller keeps no copy), then `await` the async
`httpx` call. The tunnel `url` the worker returns is rewritten to the https redirect link before it
leaves the controller (D089 — see [api-boundary.md](../architecture/api-boundary.md)).

The sessions proxy mirrors the worker's surface-③ session ops one-for-one, including the launch-cwd
candidate list (`GET /sessions/cwds`) and session-start. Session-start carries the operator's chosen
launch `cwd` as a pure passthrough (D104): when a cwd is chosen it rides as a `{"cwd": …}` JSON body,
otherwise the call sends **no body** — byte-for-byte the cwd-less wire. The controller does no cwd
validation or normalisation; resolution is the worker's single rule (D091). The shared request helper
sends a JSON body only when one is given, so every other proxied call (tunnel/status/list/stop/clear)
stays bodyless.

### The headless drive proxy (slice 075, D149/D150)

The sessions proxy also fronts the worker's **headless** drive surface — still a stateless proxy
(no per-session state; the pod IP + control token are re-resolved per call). Headless-only ops
(`create-headless` / `send` / `log` / `interrupt`) live under `/sessions/headless/…`; status/end/list
stay unified (`GET/DELETE /sessions/{name}`, `GET /sessions`), with `mode` (`interactive | headless`)
riding through the `SessionView`/`StatusSnapshot` models. `send` is a **202 passthrough** with no body.
`status`'s optional wake-on-idle `waitMs` is capped worker-side at 10 s, safely under the shared 15 s
worker-client read timeout, so it stays a normal buffered call.

The **response** endpoint (`GET /sessions/headless/{name}/response`) is the controller's **first and
only streaming surface**: it forwards the worker SSE straight through a FastAPI `StreamingResponse`
over an httpx **streaming** GET, yielding the raw `event:`/`data:` bytes verbatim (a dumb passthrough —
the controller neither parses nor re-frames them; the ① consumer does). It rides a **dedicated
streaming client** (`sessions_stream_http_client`, `STREAM_TIMEOUT` — ~60 s read, ≈3× the worker's
20 s heartbeat), NOT the shared 15 s worker client, which would kill a quiet-but-alive stream between
heartbeats. The upstream status is read **before the first byte**, so a non-200 upstream maps to a
clean problem+json (below) with no partial stream; the ① caller disconnecting closes the upstream
stream so the worker turn unwinds (D150).

### The project-command proxy (slice 076, D152)

`ProjectService` (`projects.py`) fronts the worker's ③ project-command surface — `GET /projects`
(the env-wide list) and `POST /projects/{verb}` (`kc project setup|build|test|lint`, optional
`project` selector) — with the same stateless shape as the tunnel/session proxies: re-resolve the
env's `(pod IP, control token)` per call (env must be `running`, else `409`; unknown env is the
controller's own `404`), then `await` the worker call. The controller keeps **no** project state and
does no verb validation — `{verb}` is proxied one-for-one, so an unknown verb is the worker's `404`.

Unlike every other proxy, project commands ride a **dedicated long-read-timeout client**
(`project_worker_http_client`, `PROJECT_COMMAND_TIMEOUT` — ~600 s read), **not** the shared 15 s
worker client: a `build`/`test`/`setup` can legitimately run for minutes, and the shared client would
kill it mid-run. A command that **runs but fails** (a red test, a nonzero build) is **data** — the
worker returns it as a `200` `ProjectCommandResult` with `ok=false`/nonzero `exitCode`, and the proxy
passes that straight through rather than turning it into an HTTP error.

## Error mapping

A transport failure (connect refused, timeout, DNS) becomes `WorkerUnreachable`, which the API layer
maps to `502 worker_unreachable`; a missing pod IP or control token is the same `502`. The env not
being `running` is the controller's own `409 conflict`. A worker-origin non-2xx is reconstructed as
the controller's problem+json: a worker `404` → `404 not-found`; a worker **`409` → `409 session-busy`**
(the headless-send busy signal — the no-queue design's "busy, re-poll" marker, kept **distinct** from
the env-not-running `409 conflict` by its problem `type` so an ① driver can tell them apart, M3);
everything else (incl. `500`) → `500 internal`. The streaming `response` proxy resolves + reads the
upstream status before the first byte, so the same map applies with no partial stream. This is the
only place controller→worker HTTP lives; routes call typed service methods, never raw `httpx`.

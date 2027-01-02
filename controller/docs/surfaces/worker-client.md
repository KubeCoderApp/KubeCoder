# The worker control client (surface ③, outbound)

Everything the controller sends *south* into a per-env worker goes through `WorkerClient`
(`worker_client.py`) and the seven services that wrap it — `tunnel.py`, `editor.py`, `sessions.py`,
`projects.py`, `rename_service.py`, `ssh_identity.py`, `https_certificates.py`. The `httpx` clients it
rides and their timeout regimes are [wiring.md](../architecture/wiring.md); the inbound ① half of the
boundary is [api-boundary.md](../architecture/api-boundary.md).

## What it is for, and what it is not

The worker serves a small control API on a dedicated in-pod port (`44555` — high and reserved, so it
never collides with a catalog or app port) on the pod IP, and every request carries the env's control
token as a bearer (D004, D063 — [auth.md](../architecture/auth.md)). The controller reaches it
**only** for things that must happen while the pod runs: the code-tunnel proxy, the editor-token read,
the session proxy, the project-command proxy, the live display-name push, the SSH host-identity push,
the HTTPS certificate push, and a `/status` read ([notifications.md](notifications.md)). It never
tells the worker what it did with an answer: the surface is a read, a command and — for the three
pushes — a state-delivery surface, never a handshake. It never polls the worker for env state — that
comes from the [watch](../state/watch.md).

The pushes differ in what a failure costs. The display-name push is cosmetic and swallowed.
The host-identity `PUT` and the certificate `PUT` carry what only the controller can give, so each is
retried on the next tick of its own loop until the worker holds it
([ssh-host-identity.md](../state/ssh-host-identity.md),
[https-certificates.md](../state/https-certificates.md)); the whole of it goes every time, so a
retry needs no read-back and a partial delivery cannot exist.

The reverse direction does not exist: there is **no worker→controller surface** (D002). The one
server-push channel is still a stream the *controller* dials ([notifications.md](notifications.md)),
so the call graph stays single-directional and a worker never needs to know where its controller is.

## Every proxy is stateless and re-resolves per call

`tunnel.py`, `editor.py`, `sessions.py` and the project run in `projects.py` share one shape: resolve the env's
`(pod IP, control token)` **off the event loop** (`anyio.to_thread` — the read touches k8s and
disk), then `await` the async `httpx` call. Resolution is the enforcement point: an unknown env is
the controller's own `404`, an env that is not `running` is `409 conflict`, and a missing pod IP or
unreadable token is a `502`. The last two refuse in **one shared wording**: both fire on an env the
store already calls `running`, so neither is a cause the caller can act on differently, and which of
them fired goes to the log at `debug` rather than onto the wire. The token is read back from the
per-env Secret on every call because the controller generates it at bring-up and keeps no copy
(D019). No proxy holds per-session or per-project state, so a controller restart costs a caller
nothing but the in-flight request. (An env whose worker cannot answer still has a session set — but
that one is read off the worker's own registry on the share, not through these proxies:
[status-derivation.md](../state/status-derivation.md).)

`WorkerClient` itself sends a JSON body **only when one is given** and query params only when
present, so a bodyless op stays byte-for-byte the wire the worker's no-body paths expect.

## Sessions

The session proxy mirrors the worker's session ops one-for-one, session start among them; the
launch-cwd list is no proxy — the controller computes it off the share
([launch-cwds.md](launch-cwds.md)). Start is a **whole-model** passthrough: the parsed
`SessionStartRequest` is dumped by alias with its unset fields dropped and posted as it stands, so
nothing on the way down enumerates a field and a body the route accepted reaches the worker
verbatim. A start given no body sends none; one given an empty body sends an empty body. The
controller validates neither half of it — the operator's chosen launch `cwd` resolves by the
worker's single rule (D091, D104), and the first instruction is the worker's to hand the launched
session ([first-instruction.md](../../../worker/docs/sessions/first-instruction.md)). The tunnel
proxy is the same shape; the `url` the worker reports is rewritten into the redirect link at the
route layer, not here (D089, [redirect-routes.md](../architecture/redirect-routes.md)).

### The headless drive proxy (D149/D150)

The same proxy fronts the worker's **headless** drive surface. Headless-only ops (create / send /
log / interrupt) live under `/sessions/headless/…`; status, end and list stay unified
(`GET`/`DELETE /sessions/{name}`, `GET /sessions`) with `mode` riding through the wire models.
`send` forwards its request model whole, `midTurn` included, and is a 202 passthrough with no body;
the unified status endpoint's wake-on-idle `waitMs` is capped worker-side at 10 s — well under the
shared client's read timeout, so it stays an ordinary buffered call.

`GET /sessions/headless/{name}/response` is surface ①'s one *passthrough* stream — as against the
[pushed environment state](env-state-stream.md), whose frames the controller composes itself: a
FastAPI `StreamingResponse` over a streaming `httpx` GET that yields the worker's
`event:`/`id:`/`data:` bytes verbatim, in either format. Neither parsing nor re-framing them is what keeps the proxy stateless — the ① consumer parses. It rides a **dedicated streaming client** whose read timeout
outlives the worker's heartbeat interval, never the shared worker client, which would kill a
quiet-but-alive turn between heartbeats. The upstream status is read **before the first byte**, so a
non-200 renders as clean problem+json with no partial stream; closing the generator — a caller
disconnect or a normal end — exits the stream context so the worker's turn reader unwinds.

### The project-command proxy (D152)

`ProjectService` fronts `POST /projects/{verb}` (`kc project setup|build|test|lint`, with an
optional component selector). The env's project list is not proxied: the controller reads it off the
share itself ([project-list.md](project-list.md)). The controller keeps no project state and
validates no verb — `{verb}` is proxied one-for-one, so an unknown verb is the worker's `404`. It
rides a **dedicated long-read-timeout client** because a build, test or setup can legitimately run
for minutes.

A command that **runs but fails** — a red test, a nonzero build — is **data, not an error**: the
worker answers `200` with `ok=false` and a nonzero `exitCode`, which the proxy passes straight
through rather than manufacturing an HTTP failure out of a working command. A `build`, `test` or
`lint` in which nothing ran is the same: a `200` with `nothingRan=true` and `exitCode` 3, passed
through untouched.

## Error mapping

A transport failure (connection refused, timeout, DNS) becomes `WorkerUnreachable`, which the API
layer maps to `502 worker-unreachable`; a missing pod IP or control token is the same `502`. A
worker-origin non-2xx is reconstructed as the controller's own problem+json rather than forwarded:

- a worker `404` → `404 not-found`;
- a worker `409` → **`409 session-busy`**, the headless-send busy signal. A send the session refuses
  is never queued, so an ① driver needs a "busy, re-poll" marker it can act on, and it must stay
  distinguishable from the controller's own env-not-running `409 conflict` — the two share a status
  code and differ only by problem `type`;
- everything else, including `500` → `500 internal`.

The headless **create** relays two worker refusals instead of mapping them, because their cause is
the caller's to fix and only the worker can name it: a worker `400 validation-error` — a `KUBECODER_`
env NAME, a sandbox scope the worker cannot hold — answers `422 validation-error`, ①'s one
malformed-request code, and a worker `409 capability-unavailable` — a sandboxed create on a pod
composed without the sandbox profile — answers `409 capability-unavailable`. Each carries the
worker's own `title` and `detail`, the cause naming the path or the missing configuration, and logs
at `debug` as an ordinary result. The relay keys on the worker's status alone (`SessionService._proxy`'s
`refusals`, `_CREATE_REFUSALS`), since the create route answers 400 and 409 with nothing else; every
other status it answers, and every other op, keeps the map above.

That map is the **session** proxy's. Each proxy family owns its own, because a worker `409` means
something different at each: the project proxy maps only `404` (an unknown verb or component) and
sends everything else — a `409` included — to `500 internal`, and the tunnel proxy maps `409` to
`409 capability-unavailable` (the deployment composed no tunnel for the env, the only error the
worker's three tunnel routes raise) and everything else to `500 internal`. The editor-token read maps
the same way, its `409` meaning the editor holds no token yet — its start still ahead, or a token the
worker could not write — and is the one proxy whose answer is a secret: the token rides the response
body alone, read afresh on every call, and nothing here logs it, the `httpx` error text naming the URL
and status and never the body. The four are deliberately **not** converged behind one parameterised
helper; what they share is the shape —
resolve, call, map, log the raw text under an `env=` tag. The tunnel's map is also what keeps the
unauthenticated `tunnel/open` collapse total: that route catches `ProblemException` *specifically*,
so an unmapped worker error would escape it as a `500`
([redirect-routes.md](../architecture/redirect-routes.md)).

The worker's raw error text is logged, never surfaced: a problem's `title`/`detail` are rendered
verbatim to the operator, and an `httpx` message leaks the pod IP and the internal URL. A mapped
404/409 logs at `debug` — its curated title already explains an expected outcome — while the `500`
fall-through logs at `warning`, because there the operator's copy says only that the environment
failed and the diagnostic has to be findable. The slug catalog and its status mapping are
[errors.md](../architecture/errors.md).

This module is the only place controller→worker HTTP lives; routes call typed service methods, never
raw `httpx`. A test drives every client call over a mock transport and asserts the `(method, path)`
set is a subset of the shared surface-③ route fixture, so a one-sided route rename reds — the
mechanism is [route-inventory.md](../../../packages/kubecoder-contracts/docs/route-inventory.md).

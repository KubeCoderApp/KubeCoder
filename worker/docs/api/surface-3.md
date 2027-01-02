# Surface ③ — the control API

The worker's control API (`internal/server`, built by `New`) is surface ③ — inbound from the
controller (south). It is a plain `net/http` mux bound on the control port (`0.0.0.0`, default 44555).
Routes hold **no logic**: each delegates to the runtime's capability, setup, or session seam and
serialises the result. The contract is `api/worker-api.md`.

Two conventions bind every route here. Write bodies are decoded **forgivingly**, so a malformed body
is never a 4xx — it falls back to defaults. The two `PUT`s, of the SSH host identity and of the HTTPS
certificate, are the deliberate exception: each carries secret material, so a body it cannot use is
refused (a 500) rather than defaulted into a broken identity. And the bearer wrap is applied **per
route**, not as mux middleware, so a newly added route is unauthenticated until its author wraps it
([auth.md](auth.md)).

## The routes

The table below is a reading aid. The **authoritative** list is the shared route fixture
(`contracts_fixtures/surface3_routes.json`), asserted against the live mux by the server suite with a
negative self-check so one-sided path or status drift fails; the controller's worker-client test reads
the same fixture. Add a route there, not only here.

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET /healthz` | none | liveness |
| `GET /readyz` | none | the load-bearing ready signal — 503 until setup completes |
| `GET /status` | bearer | the full `WorkerStatus` snapshot (phase + capabilities + setup + the env's whole session set), plus `setupFinal` — whether that `setup` block is the advisory sequence's last one |
| `GET\|POST\|POST /capabilities/code-tunnel[/start\|/stop]` | bearer | tunnel status / start / stop |
| `GET /capabilities/sshd` | bearer | the sshd capability's `SshdStatus` |
| `PUT /capabilities/sshd/host-identity` | bearer | the controller's host key + certificate push → 204 |
| `PUT /capabilities/https/certificate` | bearer | the controller's push of the certificate for the env's HTTPS ports, with its key → 204 |
| `GET /capabilities/editor/token` | bearer | the environment's editor token (`EditorToken`); **409 `capability-unavailable`** while the editor holds none |
| `POST /sessions` | bearer | start an interactive session at an optional `cwd`, with an optional first instruction |
| `GET /sessions` | bearer | the **unified** cross-kind list (both kinds; each view carries `mode`) — the same set `/status` carries |
| `GET /sessions/{name}` | bearer | the **unified** status snapshot (either kind); optional wake-on-idle `waitMs` |
| `DELETE /sessions/{name}` | bearer | the **unified** end (kind-aware: headless teardown or tmux stop); idempotent 204 |
| `POST /sessions/headless` | bearer | create a headless session → 200 status snapshot; **400 `validation-error`** for a `KUBECODER_` env NAME or a sandbox scope it cannot hold, **409 `capability-unavailable`** for a sandboxed create on a pod without the sandbox profile — nothing created either way |
| `POST /sessions/headless/{name}/messages` | bearer | send a turn → **202 no body**; **409 `session-busy`** if busy, save an opted-in (`midTurn`) send the turn in flight takes in; 404 unknown |
| `GET /sessions/headless/{name}/response` | bearer | the **response SSE stream** (`waitMs`/`offset`/`format`); see below |
| `GET /sessions/headless/{name}/log` | bearer | condensed-log `head`/`tail` (condensed lines only) |
| `POST /sessions/headless/{name}/interrupt` | bearer | interrupt the in-flight turn → **204 no body** |
| `POST /projects/{verb}` | bearer | run `kc project <verb>` across the env's repos; `404` unknown verb/component, `500` malformed manifest |
| `POST /env-name` | bearer | the live-rename push: rewrite/remove the per-pod env-name file (204) |
| `GET /notifications` | bearer | the SSE notification stream |

`/healthz` and `/readyz` are unauthenticated (Kubernetes probes); `/readyz` reports per-step setup
progress and is 503 until ready (see [../setup/state-machine.md](../setup/state-machine.md)).
Everything else requires the per-env bearer token (see [auth.md](auth.md)).

## Conventions

- **Capability shape.** A capability is a runtime interface (`CodeTunnel`, `Sshd`, `Editor`, `Https`,
  `Sessions`) fronted by a thin route; each switchable capability's routes first call their own
  enablement check — `requireTunnelEnabled`, `requireSshdEnabled`, `requireHttpsEnabled` — which 409s
  `capability-unavailable` when the env config doesn't compose it. The editor has no switch, so
  its token route has no such check: it 409s only while the editor holds no token yet.
- **Idempotent mutations.** `DELETE /sessions/{name}` returns 204 even for an unknown/already-stopped
  name, and tunnel `stop` is a no-op when inactive — mirroring the controller's idempotent-lifecycle
  contract.
- **An empty list drops its key.** Collections default rather than being required, so the generated
  projection tags them `omitempty` ([contracts.md](../contracts.md)) and a zero-length list is not
  serialized at all — `GET /sessions` with no session of either kind answers a bare `{}`, and
  `/status` sends no `sessions` key at all under the same rule. A
  surface-③ consumer reads an absent list key as the empty list: **never** `null`, never `[]`.
  `{"sessions": []}` is what surface ① carries, because the controller re-serializes the proxied
  read through models that never drop an unset field (D083).
- **Surface-③ start carries an optional cwd and an optional first instruction.** `POST /sessions`
  decodes the generated `SessionStartRequest{Cwd, InitialPrompt}` **forgivingly** — a present `cwd`
  launches (and records, D081) the session in that directory through the single rule (D091), and a
  present `initialPrompt` reaches the launched Claude as that session's first user turn
  ([../sessions/first-instruction.md](../sessions/first-instruction.md)); an
  absent/empty/malformed/extra-field body defaults to the env's cwd, seeds nothing and never 4xxs
  (D104). The candidates a picker offers follow the
  [launch-cwd rule](../sessions/launch-cwd-discovery.md). Its **response** is the pure
  session result with `deliverable` stripped — that field belongs to the localhost create, whose caller
  has a window to route to ([localhost-subpath.md](localhost-subpath.md)); the controller has none.
- **The live-rename push (`POST /env-name`).** The controller pushes the env's new display name here
  on a rename so the running pod's `/run/kubecoder/env-name` file (which feeds the in-pod shell
  prompt) reflects it without a restart. The body is the inline `{"name": "<trimmed>"}` — **not** a
  shared contract model, kept off the worker Go-codegen closure — decoded **forgivingly** like
  `POST /sessions` (a decode error / empty body leaves the name `""` and clears the file; the sole
  caller, the controller, always sends a well-formed body). A non-empty name rewrites the file; an
  empty name removes it; the route answers **204**. A local write/remove failure surfaces a **500**
  problem+json, but that 500 is **worker-internal best-effort** — the controller treats the push as
  best-effort and swallows any failure (CT-07), so it is an honest internal-failure code we report,
  **not** a controller-relied-on contract guarantee (the wire contract lists `[204, 401]`).
- **The host-identity push (`PUT /capabilities/sshd/host-identity`).** The controller sends the
  env's **whole** SSH host identity every time — no partial update, no read-back — and the
  capability parses both halves before anything on its volume moves
  ([../capabilities/sshd.md](../capabilities/sshd.md)). A body that does not decode, or a key or
  certificate that does not parse, is a **500** over an untouched identity, so the two failures map
  the same way. Success is **204**. `certificate: null` is meaningful — it means "no certificate in
  play" — so an empty string is a rejection, not an omission.
- **The certificate push (`PUT /capabilities/https/certificate`)** is on the same terms: whole every
  time, no read-back, and a **500** over an untouched certificate for a body that the capability
  refuses ([../capabilities/https.md](../capabilities/https.md#the-certificate)).

## `GET /status` carries the session set

`/status` answers with the env's **whole** session set beside the capability blocks: both kinds, from
the same `Coordinator.List` merge `GET /sessions` serves and in **that** route's by-name order, never
the localhost list's recency order. So one controller pull answers "what sessions exist, with title
and mode" and no second call is owed — which is what lets the fleet stream carry the set without a
round trip per poke ([notifications.md](notifications.md)).

Nothing is stored: the set is derived per pull, each half snapshotted under its own producer's lock
and the title / last-activity enrichment run off both (WK-08,
[../sessions/session-title.md](../sessions/session-title.md)).

## The headless session drive

The worker exposes **one drive primitive** for the [headless engine](../sessions/headless-engine.md)
that serves two consumers (the MCP toolset and the `kc session` CLI) — not one toolset mirrored. Both
this token-protected ③ surface and the unauthenticated [localhost sub-path](localhost-subpath.md)
mount the **same** handlers over the one cross-kind Drive coordinator (`internal/drive`) — and
`/status` is that merge's third reader, off the same coordinator rather than a route of its own: the
headless-only ops carry `headless` in the path; **status / end / list are unified across both kinds**
on the kind-agnostic path. A name lives in exactly one kind (the single
[cross-kind name authority](../sessions/registry-and-tmux.md)), so every `{name}` op dispatches by
which kind owns it. Route precedence is Go 1.22 most-specific-wins: the literal
`/sessions/headless…` takes precedence over `/sessions/{name}`, and auto-assigned names are
`claude`,`claude-N`, so there is no real collision.

- **`send` → 202 no body; `interrupt` → 204 no body.** No endpoint returns another endpoint's shape.
  A `send` the session refuses — a plain one while it is busy, an opted-in one while its turn is
  ending or being interrupted ([worker-api.md](../../../docs/api/worker-api.md#send-a-turn)) — is a
  **409 with the dedicated `session-busy` problem type** (not the generic `capability-unavailable`)
  so the controller ① can pass "busy, re-poll" through distinctly from its own env-not-running 409.
  An unknown / non-headless name on any headless op is 404.
- **The unified status `waitMs` is capped at 10 s.** `GET /sessions/{name}?waitMs` is a buffered JSON
  endpoint riding the controller's shared 15 s worker client, so a larger `waitMs` is clamped to 10 s
  — it can never long-poll past that read timeout into a spurious 502. The response SSE (a dedicated
  streaming client) has **no** such cap.

### The response SSE stream

`GET /sessions/headless/{name}/response` is a **Server-Sent-Events** stream built on the exact
pattern of the [`/notifications`](notifications.md) handler (the `http.Flusher` check, the
`text/event-stream` / `no-cache` / `keep-alive` headers + initial flush, a 20 s `: keepalive` ticker,
`ctx.Done()` for client disconnect, and the shutdown-drain arm). It differs in what it streams: the
engine's typed events, from the file the `format` query parameter picks. The default — `format`
absent, empty or `condensed` (D150) — frames the condensed log as `event: log`(`LogEvent`) and
`event: message`(`MessageEvent`) frames in log order, emitted **unconditionally**, each `data:`
payload the marshaled Task-01 contract model. A `message` frame carries one main-thread assistant
message's whole text, its `final` flag (true when its text is a `result`'s) and its turn: the log
holds one message line per settled message beside the condensed lines
([../sessions/headless-engine.md](../sessions/headless-engine.md)). `format=raw` frames the raw file —
`claude`'s own stdout, less the nudge's turn short of its `result` (D291, same doc) — as `event: raw`
frames, each an `id:` carrying the raw file's byte offset after the line and a `data:` carrying the
line as it is, no model; that `result`'s frame alone carries a `tag: nudge` field between the two
(D301). Either format ends on a terminal `event: result`(`ResultEvent`) — or, for a bounded `waitMs`,
an `event: incomplete`(current `HeadlessStatus`) end marker. `offset` (default 0) replays the
format's file from that byte offset first, so a reconnecting client resumes exactly, off a `log` or
`message` frame's `offset` or a `raw` frame's `id:`. Heartbeats keep the connection open through a
quiet turn — there is **no** fixed poll ceiling; the only interface constraint is heartbeat interval
< the proxy read timeout. Any other `format` is a 400 `validation-error`, and an unknown/non-headless
name a 404, both **before** any header is written, so each is a clean problem+json with no SSE body.

- **Errors** are RFC 9457 problem+json (see [problem-json.md](problem-json.md)).

## The remote project-command surface

One route exposes the [`kc project`](../project.md) runner **remotely**, so the north MCP adapter (a
controller ① client) can run an env's curated automation without an interactive session. The handler
holds **no** fan-out logic — it delegates to the `runtime.Projects` seam (`internal/projects`), which
fans the **single-repo, cwd-bound** `kc project` core out over the env's `repoDirs` — the manifest's
declared repo dirs alone, in configured order — setting cwd = each repo root per invocation. It reuses the `projectcli` reader + runner over its injectable `Deps` seams (a
per-repo byte source + subprocess runner), so the fan-out is unit-tested with fakes.

**`repoDirs` is the whole fan-out, deliberately (D203).**
[Launch-cwd discovery](../sessions/launch-cwd-discovery.md) starts from that same list and then goes
wider, so a repo cloned inside a running pod is a launch folder but **not** a fan-out target. That
divergence is the boundary, not an oversight: the manifest is what the environment declares itself to
be, and a clone an agent made inside a running pod is not something the remote surface may be pointed
at from outside. An in-pod agent that wants such a repo's tests reads its
`.kubecoder/project.yaml` and runs them itself — ad hoc, and an understood risk on someone else's
repo — which is a different act from a north caller invoking a verb over surface ①.

- **`POST /projects/{verb}` → `200` `ProjectCommandResult`.** `{verb}` ∈ `setup|build|test|lint`
  (an unknown verb is a **404** before any repo is touched). The optional `ProjectCommandRequest`
  body carries a `project` component selector (absent = **all** components in all repos), decoded
  **forgivingly** like the other ③ write routes. The run fans out over the env's repos in
  `repoDirs` order, stopping where the verb itself stops — `setup` and `build` at the first repo whose
  run exits non-zero, `test` and `lint` not at all (every repo runs, and a non-zero exit is carried if
  any of them failed; [../project.md](../project.md)) — and captures the terse init.d-style transcript
  + exit code. The captured `output` is
  always the **no-TTY, uncoloured** layout — the fixed four-space gap before `[  OK  ]`/`[FAILED]`,
  never the terminal-width-aligned or colour-marked one `kc project` prints on a real terminal (see
  [../project-output.md](../project-output.md)). That is a property of **construction**:
  the fan-out's `projectcli.Deps` carries neither a width nor a colour decision, so this wire payload
  cannot drift with whatever terminal the daemon happens to have been started with. Nor does it
  carry a tail or a run log, so the transcript holds no output under a passing statement and no
  line naming a file in this pod. **A command that
  runs but fails is a normal `200` `{ok:false, exitCode:<nonzero>, output, nothingRan:false}` — not an
  HTTP error.** So is a `build`, `test` or `lint` in which no repo ran anything — each lacking a
  manifest, the selected component, or a statement for the verb: `exitCode` `3` with
  `nothingRan:true` (`projectcli.ReportsNothingRan`). Such a repo neither sets the code nor stops the
  fan-out, so a mixed run's code comes from the repos that ran. A `project` selector present in
  **no** repo is a **404**; a malformed manifest a **500**.

# The localhost sub-path

A second listener, bound to `127.0.0.1:44556` only, serves an **unauthenticated** sub-path for in-pod
callers (D071) — the session routes, the VS Code viewer claims and the two pokes Claude's own hooks
make. It is
the deliberate, localhost-scoped exception to the API boundary: same-
pod callers (the connect CLI, the VS Code extension and the hook scripts the worker generates)
shouldn't need the per-env control token, and
binding to loopback keeps that token boundary intact for every **off-pod** caller — while deliberately
trusting every co-pod container
(the [pod-internal trust model](../../../docs/platform/pod-internal-trust.md)).

## The bind excludes off-pod callers

`server.NewLocal` (`internal/server/localserver.go`) mounts the `/local/*` routes and carries **no**
`requireToken`. The surface-③ mux (`server.New`) keeps the token on every protected route and **never
mounts a `/local/*` route**, so a `/local/*` request against the pod IP is a 404 — proving off-pod
exclusion is enforced by the bind, not a path check. Within the pod the surface is unauthenticated by
design: every co-pod container is deliberately inside the trust boundary
([pod-internal trust model](../../../docs/platform/pod-internal-trust.md)). Both listeners reuse the **same** `rt.Sessions` seam; there is
no second registry/tmux implementation.

## The routes

- `GET /local/sessions` — the **unified** session list. It is **cross-kind**: both the interactive
  (tmux-backed) and the headless (driven-engine) sessions, each view carrying its **required `mode`**
  discriminator and its **required `title`** (the worker-derived display label — Claude's own
  resume-list title read from the session's transcript, else the session's name, so it is never
  empty; see [../sessions/session-title.md](../sessions/session-title.md)), merged by the **same**
  cross-kind Drive coordinator surface ③'s `GET /sessions` uses ([surface-3.md](surface-3.md)) — one
  merge, two front doors, no second implementation. Both transcript-derived fields — the title and
  `lastActivityAt` — mean the same thing on both listeners; this list differs from ③'s in exactly one
  way:
  - **The order.** Most-recently-active first (③ sorts by name), so the picker renders in order from
    one call. Interactive views sort on the **derived** `lastActivityAt` (the last message RECORD in
    the transcript, not the file's mtime; see
    [../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md#the-last-activity-derivation));
    a headless view keeps the engine's own clock, which every request to the session resets
    ([../sessions/headless-engine.md](../sessions/headless-engine.md#the-1-hour-idle-reaper)) — the
    transcript derivation is the interactive kind's answer only. The sort spans **both** kinds, so a recently-driven headless
    session outranks every interactive one.

  **Both** transcript reads — the title derivation and the last-activity read — run **off** the
  owning lock, from a snapshot taken under it (the manager mutex for interactive views, the engine
  lock for headless ones). The two halves are each computed under their **own** lock, which is
  released before either returns; the merge + sort then run over the two results **outside both**, so
  the path never holds one lock while taking the other. No headless session and an empty registry
  yield a bare **`{}`**: the generated `sessions` field carries `omitempty`, so a zero-length list
  drops the key entirely — never `null`, but never `[]` either. **Read the absent key as the empty
  list**; `{"sessions": []}` appears only on surface ①, where the controller re-serializes the
  proxied read through its own models (D083).

  The connect CLI's routing and its Reconnect tab are **interactive-only**, which they keep via a
  **client-side** filter on `mode` — see [../sessions/connect-cli.md](../sessions/connect-cli.md).
  The in-pod VS Code session-restore extension filters the same way for its own restore plan.
- `POST /local/sessions` — start a fresh session in the request body's **cwd** (the connect CLI's
  resolved launch cwd) and return its identity **plus `deliverable`**. The body is decoded
  **forgivingly**: an empty/absent/malformed body yields cwd `""` (default to the env cwd) and both
  ids `""`, never a 4xx — the localhost surface is the CLI's own trusted in-pod client
  (`StartRequest` is a worker-local, non-contract shape, D082, so carrying these fields needs no wire
  change). It carries **no first instruction** — that field is surface ③'s alone
  ([../sessions/first-instruction.md](../sessions/first-instruction.md)), so an in-pod create always
  launches bare. The body also carries an optional
  `suppressEmit` boolean: `true` (the CLI's `--attach` path when the invocation carries no launch id)
  creates **without** emitting an open-session signal, so a connected extension does not *also* open a
  transient terminal — and two optional ids, each **omitted when empty**: **`windowId`**, the id of
  the VS Code window whose terminal ran `kc` (`KUBECODER_VSCODE_WINDOW_ID`, read once per
  invocation), where empty means "no originating window" and opens in every window; and
  **`launchId`**, the id of the one extension-launched panel whose own process this `kc` is
  (`KUBECODER_VSCODE_LAUNCH_ID`, read the same way), where empty means the extension did not launch
  this invocation. On a
  normal create the worker emits one open-session signal carrying both (see below); the
  response is the worker-local `StartResponse` = the wire `SessionOpResult` fields **plus**
  `deliverable` (a connected subscriber would have **accepted** the emitted signal — see the
  deliverability rule below).
- `POST /local/sessions/started` — the Claude `SessionStart` hook's **started-session report** (the
  hook's loopback POST; see [../setup/claude-launch.md](../setup/claude-launch.md)). The body is a
  worker-local, **non-contract** shape `{ name, sessionId, cwd, lastActivityAt, source }`
  (no wire change / no drift-gate impact, D082), decoded **forgivingly** — an empty/absent/malformed
  body folds nothing/zero, never a 4xx (the localhost surface is the trusted in-pod client). The daemon
  folds the report into the registry under the manager mutex (arrival-order-independent), except a
  `startup` from a claude nested in the session
  ([../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md#a-nested-claude)); the response
  is `204 No Content`. Mounted **only** here, so a pod-IP request for this path against the surface-③
  mux is 404 (off-pod exclusion, not co-pod isolation). It is a literal segment distinct from `GET /local/sessions/{name}`;
  the methods differ.
- <a id="turn-boundary-poke"></a>`POST /local/sessions/activity` — the Claude **turn-boundary
  hooks'** poke: a turn of an interactive session has started or resolved, so its derived `title` and
  `lastActivityAt` may have moved (see [../setup/claude-launch.md](../setup/claude-launch.md)). The
  request carries **no body** — all it has to say is that a boundary happened — and the worker folds
  both values onto every interactive registry row whose stored values actually moved
  ([the turn-boundary fold](../sessions/registry-and-tmux.md#the-turn-boundary-fold)), so the
  derivation outlives the pod that paid for it while the live `GET /status` keeps deriving per call.
  The sole registry writer already fires the shared `status-changed` freshness signal on a successful
  persist (D126), so this route fires it itself **only** when the fold wrote nothing: a boundary
  costs the controller exactly one re-read either way, and this is not a second poke site. It answers
  `204 No Content` ([notifications.md](notifications.md)). Mounted **only** here, on the same literal-segment
  precedence as the started-session report, so the surface-③ mux answers `404`. Headless sessions do
  not use it: the engine signals from the turn boundaries it already holds in-process.
- `POST /local/sessions/{name}/open` — ask the extension to **open an existing session** by name,
  **signal-only** (it creates no session, D103). The **name stays in the path**; the body is the
  worker-local `OpenRequest`, carrying only the optional **`windowId`** and **`launchId`** on exactly
  the terms `StartRequest` does, and decoded just as **forgivingly** — an empty/absent/malformed body
  yields both `""` and still opens the session, never a 4xx. (The route posted a `nil` body before
  it carries one because it emits the **same** signal a create does, so leaving it bodiless
  would fan every reconnect out to every window.) A known name emits one open-session signal carrying
  the name, the **registry's recorded cwd** (so a cross-folder reconnect opens in the session's own
  directory) and both ids, and returns the worker-local `OpenResponse` =
  `{ "deliverable": <bool> }` — deliverability only, with no reason for an undeliverable signal. An
  **unknown name → 404 `not-found`** (mirroring `GET /local/sessions/{name}`'s mapping) and emits
  **no** signal, with or without a window id: adding a body never turns a name error into a body
  error.
- `GET /local/sessions/events` — the **open-session SSE stream** the in-pod VS Code session-restore
  extension subscribes to (D103). Response `Content-Type: text/event-stream`, long-lived, with
  `: keepalive` comment lines every 20s (like `/notifications`). Each open-session event is one bare
  frame `data: {"name":"…","cwd":"…","windowId":"…","launchId":"…"}\n\n` — a JSON object with
  **exactly** the field names `name`, `cwd`, `windowId` and `launchId` (the session name, its resolved
  absolute cwd, the VS Code window the request originated in, and the extension-launched panel it ran
  in). **Both ids are omitted when empty**, so a signal with neither is byte-identical to the pre-071
  frame. One frame shape serves **both**
  emitters — a create and an open-existing are indistinguishable to the consumer, deliberately.

  The subscriber **declares the window it speaks for** with an optional **`?windowId=`** query
  parameter carrying that window's own id. It is a query parameter rather than a header or a body
  because the route is a GET the extension already builds from a `path` option, so the declaration
  rides along on every reconnect for free. Absent, empty or unparseable means "declared none", which
  accepts every signal; a declaration is **never** validated and a subscription is **never** refused
  over one — a window that cannot subscribe is a total regression of session restore.

  Unauthenticated like every `/local/*`
  route (off-pod exclusion, not co-pod isolation), so a request against the surface-③ pod-IP mux is 404. The stream
  is **best-effort with no replay** (parity with `/notifications`); on a no-flusher writer it is 500,
  a client disconnect (request ctx done) makes the handler return and unsubscribe, and a **worker
  shutdown broadcast** likewise ends the handler promptly (the open-session hub's drain, parity with
  `/notifications`; see [../startup-and-lifecycle.md](../startup-and-lifecycle.md)).
- `GET /local/sessions/cwds` — the **launch-cwd candidate list** (the folders carrying a tracked
  `CLAUDE.md` across every git repo the env can see), the **same** list as surface-③
  `GET /sessions/cwds` from the same discoverer (D104), carrying the env's **configured launch
  folder** (`configuredCwd`, the cwd a body-less start resolves to, in that same `/work`-relative
  form) beside them. An empty discovery drops the `cwds` key exactly as `sessions` does above — read
  its absence as the empty list — but the body is never a bare **`{}`**: `configuredCwd` carries no
  `omitempty` and is always present.
  Unauthenticated like every `/local/*` route (off-pod exclusion, not co-pod isolation),
  so a request against the surface-③ pod-IP mux is 404. The discovery routine + its per-folder
  HEAD-keyed cache are in [../sessions/launch-cwd-discovery.md](../sessions/launch-cwd-discovery.md);
  the in-pod client that consumes it is the connect CLI, which fetches the candidates before it
  constructs the picker ([../sessions/connect-cli.md](../sessions/connect-cli.md)).
- `GET /local/sessions/{name}` — the **unified status snapshot** for either kind. It
  reshaped from the old connect-info `SessionView` to the `StatusSnapshot` the
  cross-kind Drive coordinator returns (interactive `attached` from the daemon-side tmux-attach
  detection; headless status/turn/sessionId/agent/model; the required `title` on both kinds), with
  the same optional wake-on-idle `waitMs`
  (10 s ceiling) as ③. An unknown name is 404 `not-found`. `kc session status` is its first real
  in-repo consumer — `localclient.Client` exposed no single-session read before.
- `DELETE /local/sessions/{name}` — the **unified end**, kind-aware (headless teardown or
  tmux stop) and idempotent (an unknown name is a 204 no-op), the same Drive coordinator as ③.
- `POST /local/viewers` — one VS Code window's **snapshot of the tmux client PIDs of the session
  panels it currently has open**, sent on the extension's heartbeat and on panel open/close. The body
  is the worker-local, **non-contract** `{ "pids": [<int>, …] }` and carries nothing else: no window
  identity and no session names, because the worker resolves the client and its session from tmux,
  which is authoritative. The worker stamps each PID as claimed now; windows report independently and
  claims **union**, so a report only ever speaks for its own panels. Decoded as **forgivingly** as the
  writes above — a malformed or absent body claims nothing and is never a 4xx, so a garbled report can
  never make the worker refuse — and answered **`204`**, since the reporter has nothing to read back.
  It is the one route here whose client is the **VS Code extension** rather than the connect CLI; what
  reads the claims is [the phantom-attach reaper](../sessions/phantom-attach-reaper.md). Every report,
  an empty or malformed one included, is also its window's heartbeat: the environment counts as in
  use while one arrived within the reaper's grace window ([../env-use.md](../env-use.md)).
- **The headless drive ops** — `POST /local/sessions/headless` (create), `POST
  /local/sessions/headless/{name}/messages` (send → 202; 409 `session-busy` as on surface ③), `GET
  /local/sessions/headless/{name}/response` (the response SSE; the CLI opens it unbounded and
  reconnects with its last `offset`), `GET /local/sessions/headless/{name}/log` (head/tail), `POST
  /local/sessions/headless/{name}/interrupt` (→ 204). These mirror surface ③ one-for-one over the
  **same** Drive coordinator (one engine, two front doors) — see [surface-3.md](surface-3.md) — but
  unauthenticated like every `/local/*` route (off-pod exclusion, not co-pod isolation), so each is 404 against the
  surface-③ pod-IP mux. The connect CLI's session list stays on `GET /local/sessions`.
### Open-session push channel + the isolation / deliverability rules (D103)

A session **create** (`POST /local/sessions`, and the surface-③ `POST /sessions` Telegram path —
both funnel through `session.Manager.Start`) and an **open-existing** request emit exactly **one**
open-session signal so a connected extension opens its terminal panel; the boot restore
(`RestoreAll`) emits **none** — it opens no new session. The signal carries the
session's name, the **recorded** registry cwd (so the terminal opens in the right directory), the
**originating window id** and the **launch id**. The Telegram path passes neither id — the bot has no
VS Code window and no panel, so its signal is unscoped and opens everywhere, and
`contracts.SessionStartRequest` carries no id field.

The two ids do different jobs and only one of them is routing. The **launch id** names the single
extension-launched panel whose own process the emitting `kc` is, and it tells the window that minted
it that the named session is already in a panel it opened rather than one to open — the consumer half
is
[vscode-extension/docs/launch-id-channel.md](../../../vscode-extension/docs/launch-id-channel.md).
`opensession.Accepts` ignores it entirely, so a signal is fanned out, accepted and counted exactly as
it would be without one; the worker never parses or validates either id.

This channel is a **separate hub instance + dedicated type** from the controller's `/notifications`
channel (the `opensession` package vs `notify`): an open-session signal is **never** delivered to a
`/notifications` subscriber and a controller forward is **never** delivered to an open-session
subscriber. The type difference makes cross-delivery impossible to even compile.

#### Deliverability is routing-aware (D143)

A subscriber **accepts** a signal iff the **signal** carries no window id, **or** the **subscriber**
declared none, **or** the two are equal (verbatim compare on an opaque token — no trimming, no case
folding). Both empty cases accept, which is what keeps the bot and plain-pod-shell paths opening in
every window, and what makes a window whose id-mint failed keep opening everything rather than
nothing. The rule lives in one place, `opensession.Accepts`, and the extension applies the **same**
predicate client-side — the two sides must agree, or `kc` reports an open that never happens.

`deliverable` is the hub's `DeliverableCount(signal) > 0` read **at emit time**: how many connected
subscribers would **accept** this particular signal. It is deliberately **not** a subscriber count —
a window id no live window declared reports **not deliverable** even with windows connected, so `kc`
falls back to attaching in the calling terminal instead of confirming a panel nobody will open.
`SubscriberCount()` survives as the SSE connect log's observability read **only**.

The **fan-out is not filtered**: `Forward` still broadcasts every signal to every subscriber, and the
extension decides for itself (and logs the skip — a panel that silently never appears is
undiagnosable). Routing governs what `kc` is *told*, not what is *sent*.

It is still **one non-blocking read under the same lock** — no round-trip and no wait for
confirmation — so the latency property the design was chosen for is unchanged. And the read and the
actual fan-out are still **not atomic**: a subscriber connecting in the gap can cause a rare
double-open (the extension's name-keyed dedup catches it) or a rare no-open (re-run `kc session`).
This is an accepted caveat, not a defect to engineer away; routing-awareness does **not** fix it.

The CLI side that drives these is the connect CLI ([../sessions/connect-cli.md](../sessions/connect-cli.md)),
reached through the `localclient` HTTP client — the only caller (no worker→controller surface, D002).

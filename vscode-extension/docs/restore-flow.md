# The restore flow

How the extension goes from "VS Code started" to "one freshly-attached panel per live
session," and how it keeps opening panels for sessions created *after* startup. The one-shot
restore decision logic is the pure `planRestore` (`lib/plan.js`); the live open-on-event
decision is the pure `planOpen` (`lib/plan.js`); the SSE read is the `vscode`-free
`lib/events.js`; the host glue is `extension.js`.

## Activation

The extension activates on `onStartupFinished` (`package.json`). On activate it creates the
`KubeCoder Session Restore` output channel (pushed to `context.subscriptions` so the host
disposes it), registers the on-demand `kubecoder.restoreSessions` command, runs the restore
once, **and** starts the long-lived open-session SSE consumer (below). **Activation never
throws** — the activation run, the command, and the SSE per-signal work are all wrapped so a
thrown/rejected error is caught and logged, never surfaced as a failed activation (EX-08 /
EX-03).

## Idempotency — two guards

VS Code does not enforce unique terminal names, so a double-open must be prevented in code.
Two guards do it:

- **A module-level in-flight guard** serializes `runRestore`: if a run is in flight, a second
  invocation awaits it rather than starting an interleaving run. This covers the
  `onStartupFinished` re-fire on a window reload racing the manual command (REQ-18 / EX-06).
- **A per-create live re-read**: immediately before creating each panel, the loop re-checks the
  live `vscode.window.terminals` set and skips a name already open — a cheap complement that
  also catches a terminal the host opened between snapshot and create.

## The planRestore pipeline

`planRestore(sessions, workspaceFolders, openTerminalNames)` is a pure transform from plain
data to an ordered list of panel descriptors:

1. **Running + well-formed + interactive filter.** Keep only sessions with `state === "running"`
   and a non-empty `name` + `cwd`; malformed entries are dropped one by one, never fatal.
   Sessions whose `mode` is `headless` are dropped here too — see
   [Interactive-only](#interactive-only-the-mode-filter) below.
2. **Workspace-folder scoping.** With no folders open, every running session is kept
   (no-folders-opens-all, REQ-07). Otherwise a session is kept only if some folder *owns* its
   cwd, where a folder `F` owns `cwd` when `cwd === F` or `cwd` is under `F` — the boundary
   compare uses `F + "/"` so `/work/a` does not own `/work/ab`. The comparison is **verbatim**,
   no normalisation or `realpath` (the D082/D087 verbatim-compare discipline). The
   **longest-owning** folder wins, so a session under nested folders opens exactly once.
3. **Numeric-aware ordering.** Sort by name with numeric collation, so `claude` < `claude-2` <
   `claude-10` (not the lexicographic order that would put `claude-10` first).
4. **Dedupe seeded from open terminals.** Seed the seen-set from `openTerminalNames` and skip
   any session whose name is already seen — folding already-open dedupe and within-list dedupe
   into one pass.
5. **Map to descriptors.** Each becomes `{ name, cwd, command, takeFocus }`; only index 0 takes
   focus.

### Interactive-only: the `mode` filter

**The restore plan is interactive-only: a `headless` session is never a restore target.** A
headless session is driven programmatically and has no tmux, ever — so there is nothing to
attach. A panel running `kc session attach <headless-name>` would poll for a session that cannot
appear and exit non-zero when the window elapses, leaving a dead panel; because index 0 takes
focus, a headless name sorting first would also steal focus. This mirrors the worker-side rule
the connect CLI already applies to its reconnect/attach picker (`isHeadless`) — same reasoning,
same exclusion, on the other consumer of the same list.

The session views the extension consumes carry a **required** `mode` discriminator —
`interactive` | `headless` — set explicitly by both the tmux and headless projections. A headless
view is running, named and cwd-carrying, so `mode` is the *only* field that distinguishes it from
a restore target.

**The filter is deliberately ahead of the list it defends against.** The localhost list the
extension reads (`ListLocal`) is tmux-only today, so the filter currently drops nothing and the
restore output is unchanged — it is inert by construction, and its unit tests pin that. It exists
because the list is being unified across both kinds (slice 087): once headless views appear on it,
an unfiltered restore would open a dead panel per live headless session on every window reconnect.
Landing the consumer-side filter first keeps every intermediate state shippable. This mirrors the
worker's own belt-and-suspenders ordering for the connect CLI's picker filter.

The filter is an **exclusion** (drop `headless`), not an interactive-allowlist: an absent or
unrecognised `mode` is **kept** (fail-open). `mode` is required on the wire, so neither is a real
case — but the readings fail asymmetrically. Fail-open's worst case on an unexpected value is the
pre-filter behaviour; fail-closed's worst case is opening **zero** panels against a worker that
does not send `mode`, silently disabling session restore wholesale.

The **SSE open-on-event path deliberately carries no such filter** (`planOpen`). Its signal is
emitted only by the interactive session manager's start/open path — the headless engine emits no
open-session signal at all — so a headless session can never arrive there, and the signal carries
no `mode` field by design.

## One create path — `openPanel()`

Both the restore loop and the live SSE handler open a panel through a **single** helper,
`openPanel(panel)` in `extension.js` — there is literally one create/attach/transient +
name-dedup path. It does the per-create live `vscode.window.terminals` re-read keyed by
`panel.name` (skip + log if already open), the transient `createTerminal` via
`buildTerminalOptions` with the sparkle icon, the `sendText(panel.command)`, and the
`show(!panel.takeFocus)`.

Each panel is created **transient** — `isTransient: true` in `buildTerminalOptions`
(`lib/terminal.js`, slice 037). This opts the terminal out of VS Code's own terminal
persistence, so VS Code does not revive it as a dead shell across a window reload. That makes
the extension the **sole opener** of session panels: it reopens exactly the currently-live
sessions, freshly attached, by construction (EX-09).

The command sent into each panel is **`exec kc session attach <name>`**, not a bare `kc session attach
<name>`. It is `sendText`'d into the panel's login shell, so the shell runs its init (resolving
PATH/env) and then `exec` **replaces** the shell process with attach; when attach exits there
is no shell prompt to fall back to, so VS Code disposes the panel rather than leaving a dead
shell. The worker side of `kc session attach` is documented in the worker's session docs.

Focus follows the descriptor: `show(false)` focuses, `show(true)` reveals without stealing
focus (EX-05). On the restore path only index 0 sets `takeFocus`; on the SSE path `takeFocus`
is always false (below).

## The live open-session SSE consumer

The one-shot restore only covers sessions present at boot. A session created **after** startup
(from Telegram or the in-pod connect CLI) is opened immediately because activation also starts
a **long-lived consumer** of the worker's unauthenticated localhost SSE channel
`GET http://127.0.0.1:44556/local/sessions/events` (D071, D103, slice 047). It sends **no**
bearer token — the loopback bind is the boundary, exactly like the `GET /local/sessions` read.

`lib/events.js` (`startOpenSessionConsumer`, `vscode`-free, `node:http` only — no SSE
dependency) consumes the byte stream:

- It buffers across TCP chunks and splits on `\n` so a `data:` frame split mid-line is
  reassembled; a blank line dispatches the accumulated `data` payload.
- It **ignores `:`-prefixed comment lines** — the worker sends a `: keepalive` comment every
  20s, and a keepalive-only idle stream (no `data:` frames for a long time) is a healthy state,
  not a drop.
- Each `data:` frame is a JSON object with exactly `name` and `cwd`; a malformed/non-JSON or
  missing-name/cwd frame is dropped quietly (single `console.warn`, like `lib/sessions.js`) and
  the stream keeps running.

For each well-formed signal, `extension.js` reads the live open-terminal names and calls
`planOpen(signal, openNames)` (the pure decision), then `openPanel()` on its result. `planOpen`
reuses the restore flow's well-formed check, name-keyed dedup, and descriptor shape, but
deliberately differs on two points:

- **No focus (C1).** `takeFocus` is **always** false on this path — no index-0 exception. An
  async Telegram-created session must not yank focus from whatever the operator is doing;
  revealing the panel still makes it appear immediately.
- **No folder scoping (C4).** `planRestore` step 2 drops a session not owned by a window
  folder; `planOpen` does **not** apply it, so a cross-folder open from the picker's Reconnect tab
  (whose cwd may be outside any window folder) opens in the carried cwd.

The startup restore and the SSE consumer are complementary, and a session present right at boot
is **not** double-opened: `planOpen` dedupes by name and `openPanel` re-reads the live terminal
set before creating (EX-04).

### Resilience and teardown

The consumer is long-lived and starts during pod bring-up, so it tolerates the worker not being
ready yet and the stream ending (EX-03):

- It **never throws** to the caller. If the worker is not yet serving (ECONNREFUSED) at start,
  or the stream ends/errors later, it **reconnects indefinitely with capped exponential
  backoff** (floor 500ms, doubling to a 5s cap). "Bounded" is the interval cap, not a give-up —
  it keeps trying for the life of the window. A successful 200 response counts as "connected"
  (the worker flushes headers before any data) and **resets the backoff to the floor**.
- It is **cancellable (C3).** `startOpenSessionConsumer` returns a disposable whose `stop()`
  halts the reconnect timer and aborts/destroys the in-flight request + socket. `extension.js`
  registers it in `context.subscriptions` (and stops it in `deactivate`) so it is torn down
  cleanly on shutdown — nothing leaks and no late callback fires after stop.

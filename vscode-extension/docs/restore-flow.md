# The boot restore

How the extension goes from "VS Code started" to one freshly-attached panel per live session. The
decision is the pure `planRestore` (`lib/plan.js`); the create is the shared `openPanel`
([panel-lifecycle.md](panel-lifecycle.md)); sessions created *after* startup arrive on a different
path ([open-session-events.md](open-session-events.md)).

## Activation

The extension activates on `onStartupFinished`. On activate it creates the `KubeCoder Session
Restore` output channel (pushed to `context.subscriptions` so the host disposes it), mints and
injects this window's id ([window-routing.md](window-routing.md)), registers every contributed
palette command ([palette-commands.md](palette-commands.md)) — the on-demand
`kubecoder.restoreSessions` among them — runs the restore once, starts the long-lived open-session
SSE consumer, stands up the environment warning surface and subscribes to the worker's setup-progress
level so a setup failure landing after activation still reaches it
([environment-warnings.md](environment-warnings.md)), and contributes the `${kubecoderRootName}`
window-title variable ([window-title.md](window-title.md)).

**Nothing wired on activation can fail it.** The activation run, the `kubecoder.restoreSessions`
handler, the per-signal SSE work and each of the warning surface's reads are wrapped so a thrown or
rejected error is caught and logged rather than surfacing as a failed activation. Registering a
command cannot fail either way, so the palette handlers that run long after activation are
deliberately left uncaught — a failure there is the command's own error to report.

The title registration is the **one deliberate exception**, on the operator's ruling:
`registerWindowTitleVariable` is an undocumented workbench command, and if a future VS Code drops or
renames it, activation must fail loudly rather than degrade silently to a default title. That is why
it runs **last** and its promise is what `activate` returns — every part of the restore path is
wired and running by the time it can reject, so a failure there costs the title, not the panels. Do
not wrap it.

## Serializing the run

`runRestore` is guarded by a module-level in-flight promise: if a run is in flight, a second
invocation awaits it rather than starting an interleaving one. This covers the `onStartupFinished`
re-fire on a window reload racing the manual command.

It serializes; it provides **no identity**. Every `createTerminal` call returns a new terminal — the
host never coalesces one onto a session that already has a panel, and offers no notion of "the
terminal for session X" — so the actual double-open guard is the identity-keyed check in
[panel-lifecycle.md](panel-lifecycle.md).

## The planRestore pipeline

`planRestore(sessions, workspaceFolders, openSessionNames)` is a pure transform from plain data to
an ordered list of panel descriptors. Its third argument is an **identity list**, not a list of tab
titles — the caller builds it from the live terminals by either route an identity takes
([panel-lifecycle.md](panel-lifecycle.md)), so terminals this extension did not create contribute
nothing.

1. **Running + well-formed + interactive filter.** Keep sessions with `state === "running"` and a
   non-empty `name` + `cwd`; malformed entries are dropped one by one, never fatally. `headless`
   sessions are dropped here too — see below.
2. **Workspace-folder scoping.** With no folders open, every running session is kept. Otherwise a
   session is kept only if some folder *owns* its cwd, where folder `F` owns `cwd` when
   `cwd === F` or `cwd` starts with `F + "/"` — so `/work/a` does not own `/work/ab`. The compare is
   **verbatim**: no normalisation, no `realpath` (the D082/D087 verbatim-compare discipline). An
   empty folder string owns nothing, guarded so it cannot scope in every absolute cwd. The
   **longest-owning** folder wins, so a session under nested folders opens exactly once.
3. **Numeric-aware ordering.** Sort by name with numeric collation, so `claude` < `claude-2` <
   `claude-10` rather than the lexicographic order that puts `claude-10` first.
4. **Dedupe seeded from the open panels.** Seed the seen-set from the identity list and skip any
   name already seen, folding already-open dedupe and within-list dedupe into one pass. Sorting
   before deduping is what makes the surviving occurrence of a duplicated name deterministic.
5. **Map to descriptors.** Each becomes `{ name, cwd, shellPath, shellArgs, takeFocus }`, and only
   index 0 takes focus. `name` is the panel's identity, not its title.

## Interactive-only: the `mode` filter

**A `headless` session is never a restore target.** It is driven programmatically and has no tmux,
ever, so there is nothing to attach: a panel running `kc session attach <headless-name>` would poll
for a session that cannot appear and exit non-zero, leaving a dead panel. Because index 0 takes
focus, a headless name sorting first would also steal focus.

The session views carry a **required** `mode` discriminator — `interactive` | `headless` — set
explicitly by both the tmux and headless projections. A headless view is running, named and
cwd-carrying, so `mode` is the *only* field that distinguishes it from a restore target. This
mirrors the exclusion the worker's connect CLI already applies to its own reconnect picker.

The filter is an **exclusion** (drop `headless`), not an interactive-allowlist: an absent or
unrecognised `mode` is **kept**. `mode` is required on the wire, so neither is a real case — but the
two readings fail asymmetrically. Fail-open's worst case on an unexpected value is the pre-filter
behaviour, a panel that would have opened anyway; fail-closed's worst case is opening **zero**
panels against a worker that does not send `mode`, silently disabling session restore wholesale.

The [live open-on-event path](open-session-events.md) deliberately carries no such filter, because
no headless signal can reach it.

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
once, starts the long-lived open-session SSE consumer (below), **and** contributes the
`${kubecoderRootName}` window-title variable ([window-title.md](window-title.md)).

**No part of the restore path can fail activation** — the activation run, the command, and the
SSE per-signal work are all wrapped so a thrown/rejected error is caught and logged, never
surfaced as a failed activation (EX-08 / EX-03).

The title registration is the **one deliberate exception**, and it is deliberate on the
operator's ruling: `registerWindowTitleVariable` is an undocumented workbench command, and if a
future VS Code drops or renames it, activation must fail loudly rather than degrade silently to
a default title. That is why it runs **last** and its promise is what `activate` returns —
every part of the restore path is wired and running by the time it can reject, so a failure
there costs the title, not the panels. Do not wrap it.

## Idempotency — two guards

Every `createTerminal` call returns "A new Terminal" — the host never coalesces one onto a
session that already has a panel, and offers no notion of "the terminal for session X". So a
double-open must be prevented in code, and the guards need an identity of their own to do it.
Two guards, one identity:

- **A module-level in-flight guard** serializes `runRestore`: if a run is in flight, a second
  invocation awaits it rather than starting an interleaving run. This covers the
  `onStartupFinished` re-fire on a window reload racing the manual command (REQ-18 / EX-06).
  It serializes; it does **not** provide identity.
- **A per-create live re-read**: immediately before creating each panel, the loop re-checks the
  live `vscode.window.terminals` set and skips a session already open — a cheap complement that
  also catches a terminal the host opened between snapshot and create.

### What the guards key on

Both the per-create re-read and the two dedup steps inside `planRestore` / `planOpen` key on an
**injected identity**, never on the terminal's displayed name. Each panel is created carrying
`KUBECODER_VSCODE_SESSION_NAME=<session>` in its `env` block (`lib/terminal.js`,
`buildTerminalOptions`), and the guards read it straight back off `Terminal.creationOptions`
(`sessionNameOfTerminal`).

The typings describe `creationOptions` as "The object used to initialize the terminal", useful
"for example to detecting ... when the terminal was not launched by this extension" — the
options **as passed**, which is exactly this use. Nothing that retitles the tab later can move
it.

`Terminal.name` is the opposite kind of value: a **display** string. The typings promise only
"The name of the terminal" (and, on the way in, "A human-readable string which will be used to
represent the terminal in the UI") — nothing about it staying what the extension passed. It is
what the tab shows, and the tab is not static: the extension pins no `name` (below), leaving the
label to the host — intended to be Claude Code's live OSC title, though whether it lands there
rather than in `${sequence}` alone depends on `terminal.integrated.tabs.title`, which is LV-03
(Triage #278). A guard keyed there would be keyed on a value the UI owns and Claude rewrites, and
its correctness would rest on runtime retitling behaviour **this repo cannot assert** — which is
the point regardless of how that check lands. Keyed on `creationOptions` it rests on nothing of
the kind.

The stake is why this is not cosmetic: a guard that stops matching does not fail loudly — it
opens a **second** panel onto the same tmux session, attaching a second tmux client, on every
later restore or open-session signal.

A terminal the extension did **not** create — the operator's own shell, another extension's
terminal — carries no injected name and reads as `''`. A panel descriptor's name is always
non-empty, so `''` can never collide with a real session: a foreign terminal is never mistaken
for a session panel, nor a session panel for it.

The `env` block is **additive**. `strictEnv` is deliberately left unset, so the injected name
layers over the inherited environment instead of replacing it — setting it would suppress the
`KUBECODER_VSCODE_WINDOW_ID` that routing injects through the extension's
`EnvironmentVariableCollection`, in precisely the terminals that carry this identity.

The identity is in-memory and per-activation, and needs to be nothing more: panels are
transient (`isTransient: true`, EX-09), so no extension-created terminal survives a window
reload. After one there are none of ours left to recognise, and restore runs fresh.

## The planRestore pipeline

`planRestore(sessions, workspaceFolders, openSessionNames)` is a pure transform from plain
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
4. **Dedupe seeded from the open panels.** Seed the seen-set from the session names the
   already-open panels carry — the injected identity above, not their tab titles — and skip any
   session already seen, folding already-open dedupe and within-list dedupe into one pass.
5. **Map to descriptors.** Each becomes `{ name, cwd, shellPath, shellArgs, takeFocus }`; only
   index 0 takes focus. `name` is the panel's identity, not a title — see
   [how a panel launches](#how-a-panel-launches-d169).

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
dedup path. It does the per-create live `vscode.window.terminals` re-read keyed by the
injected session identity (skip + log if already open), the transient `createTerminal` via
`buildTerminalOptions` with the sparkle icon, and the `show(!panel.takeFocus)`. There is no
step between the create and the show: the panel comes up already attached, because the attach
**is** its process.

Each panel is created **transient** — `isTransient: true` in `buildTerminalOptions`
(`lib/terminal.js`, slice 037). This opts the terminal out of VS Code's own terminal
persistence, so VS Code does not revive it as a dead shell across a window reload. That makes
the extension the **sole opener** of session panels: it reopens exactly the currently-live
sessions, freshly attached, by construction (EX-09).

Focus follows the descriptor: `show(false)` focuses, `show(true)` reveals without stealing
focus (EX-05). On the restore path only index 0 sets `takeFocus`; on the SSE path `takeFocus`
is always false (below).

### How a panel launches (D169)

The attach is the terminal's **own process**. Each descriptor carries an executable and an
argument vector — `shellPath: "kc"`, `shellArgs: ["session", "attach", "<name>"]` — and
`buildTerminalOptions` hands both to `createTerminal`, so the panel's process is
`kc session attach <name>` itself. **No shell is created**, and nothing is typed into one. The
worker side of `kc session attach` is documented in the worker's session docs.

Two operator-visible properties follow from that, and both were defects under the previous
design (a `name:`-carrying terminal with the line `sendText`'d into its login shell):

- **The tab shows Claude Code's live title.** The options carry no `name`.
  `TerminalOptions.name` is documented as "A human-readable string which will be used to
  represent the terminal in the UI" — a *static* title, which is what kept the tab showing the
  tmux session name instead of the OSC title Claude Code sets and tmux propagates (the worker
  sets `set-titles on` + `set-titles-string "#T"` globally, so its half was already correct).
  The panel's identity travels in the `env` block instead, which is why the guards above had to
  stop reading the displayed name **before** this landed.
- **Nothing reaches `~/.bash_history`.** `sendText` writes into an interactive shell exactly as
  if the operator typed it, and bash's `exec` builtin saves history *before* replacing the
  process image — so even the `exec`-prefixed line was recorded. A launched process has no
  shell to record it.

`kc session attach` needs nothing a shell would have set up: it reads **no** environment
variables, it is cwd-independent, and `kc` resolves off `PATH` — the controller sets `PATH` as
a pod-spec env entry on the dev container, leading with `/opt/kubecoder/bin`, so the kubelet has
it in place before any process in the container starts. The login shell's old documented
justification, that its init is what put `kc` on `PATH`, was simply **wrong**. `kc` stays a bare
name rather than an absolute path because `/opt/kubecoder` is the controller-owned
`WORKER_MOUNT_ROOT`, whose derived uses are deliberately kept in one place.

The `exec` prefix went with the shell and nothing was lost with it. Attach `syscall.Exec`s into
`tmux attach`, so the panel's process becomes the tmux client either way; when it exits, the
terminal's process has exited and VS Code disposes the panel rather than leaving a dead shell.
`exec` existed **only** to manufacture that topology out of a shell — a launched process has it
structurally. Attach's failure exits (`2` wrong positional count, `3` the session never appeared
inside its 10s poll window, `1` any other failure) are likewise unchanged: `exec` had already
replaced the shell before attach ran, so the terminal's exit status was attach's then too, and
its stderr reaches the PTY the same way. What the panel does on a non-zero exit is host
behaviour, checked by observation ([testing.md](testing.md), LV-03).

The session name reaches the process as its **own argv element**, never interpolated into a
command string, so no word-splitting or quoting layer sits between the planner and tmux.

## The live open-session SSE consumer

The one-shot restore only covers sessions present at boot. A session created **after** startup
(from Telegram or the in-pod connect CLI) is opened immediately because activation also starts
a **long-lived consumer** of the worker's unauthenticated localhost SSE channel
`GET http://127.0.0.1:44556/local/sessions/events` (D071, D103, slice 047). It sends **no**
bearer token — the loopback bind excludes off-pod callers, not co-pod ones, exactly like the `GET /local/sessions` read.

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

For each well-formed signal, `extension.js` reads the session names the live panels are
attached to and calls `planOpen` (the pure decision), then `openPanel()` on its result.
`planOpen` reuses the restore flow's well-formed check, identity-keyed dedup, and descriptor
shape, but deliberately differs on two points:

- **No focus (C1).** `takeFocus` is **always** false on this path — no index-0 exception. An
  async Telegram-created session must not yank focus from whatever the operator is doing;
  revealing the panel still makes it appear immediately.
- **No folder scoping (C4).** `planRestore` step 2 drops a session not owned by a window
  folder; `planOpen` does **not** apply it, so a cross-folder open from the picker's Reconnect tab
  (whose cwd may be outside any window folder) opens in the carried cwd.

The startup restore and the SSE consumer are complementary, and a session present right at boot
is **not** double-opened: `planOpen` dedupes on the injected identity and `openPanel` re-reads
the live terminal set before creating (EX-04).

### Window-id routing — which window opens the panel (D143)

Several VS Code windows can be attached to one env pod at once. The design assumes each runs its
own extension host — and so its own subscriber, and its own injected variable reaching only its own
terminals. **That assumption is a VS Code runtime property this repo cannot assert** (no file here
states it); it is the premise the whole section rests on, and the LV-01 note at the end is where it
gets checked. What *is* established here is the fan-out: the worker's hub **sends every signal to
every connected subscriber** (`opensession.Hub.Forward`) — it deliberately does *not* filter by
window, because the extension is the decider. So without an identity, a session started from one
window's terminal opened a panel in **all** of them. Routing (slice 071, R1) fixes that:

1. **The extension mints and injects.** On each activation it mints an opaque token
   (`lib/window.js` `mintWindowId`) and sets it on `context.environmentVariableCollection` as
   **`KUBECODER_VSCODE_WINDOW_ID`** (the `KUBECODER_` prefix rule, D106), so terminals this
   window creates inherit it. The collection is marked **`persistent = false`**: VS Code
   otherwise caches it per-extension-per-*workspace* and replays it before activation, and two
   windows on one env pod are the same workspace — a persisted id would be shared by precisely
   the two windows the routing exists to tell apart. That is what makes the id genuinely fresh
   per activation rather than a stale replay.
2. **`kc` carries it.** A `kc` run in such a terminal reads the variable once per invocation and
   sends it on both the create and the open-existing request; the worker puts it on the
   open-session signal as the optional `windowId` field, **omitted** when empty — so a signal
   with no originating window is byte-identical to the pre-routing frame.
3. **Each window decides.** `lib/plan.js` `acceptsSignal` is the single statement of the rule
   here, and `planOpen` applies it alongside the well-formed and dedup checks:

   > This window **opens** iff the **signal** carries no window id, **or** this window has no
   > minted id, **or** the two are equal (verbatim compare — the id is an opaque token).

   A signal this window declines is logged in the output channel, since a panel that
   deliberately does not appear is otherwise undiagnosable.
4. **The window declares its id when it subscribes**, as a `?windowId=` query parameter on the
   SSE dial (`lib/window.js` `declaredEventsPath`). This is what keeps the worker's *emit-time
   deliverability* read honest: it counts only subscribers that would accept the signal, under
   the same predicate (`opensession.Accepts`). Without the declaration, `kc` would print its
   "Opening session … in VS Code…" confirmation for a signal that every window declined, leaving
   a session with no panel anywhere. The declaration rides the consumer's `path` option, which
   `connect()` rebuilds on every attempt, so the indefinite reconnect loop re-declares for free.

**Why an identity, and why an extension-minted one.** The alternative discriminator was the
session's **cwd** — let a window open the panel when the cwd sits in one of its folders, the way
`planRestore` step 2 already scopes. It is fragile exactly where an id is exact: two windows on one
env pod are the same workspace and can have the **same** folder open, so a cwd names no single
window; and a session whose cwd is outside every window's folders — the cross-folder Reconnect-tab
case above — has no owner at all, so a window would have to be *elected*, which needs cross-window
coordination the extension has no channel for. An id match needs none: each window decides from the
signal alone, against a value only it holds. The id is **minted and injected by the extension**
rather than read from a VS Code-native per-window variable because no such variable is reliably
available to a window running over a remote tunnel — which is how these windows reach the env pod in
the first place.

**What this amends.** Routing changes *which* windows open a panel, and nothing else on this path.
Before it, the unfiltered fan-out above meant every connected window opened every signalled panel;
now a signal carrying a window id opens in the originating window alone, and a signal carrying none
still opens in every window. **C1 and C4 are not amended** — the window-id check *composes* with
them rather than replacing them (`lib/plan.js`). In particular `planOpen` is never handed
`workspaceFolders`, so it folder-scopes nothing whether or not the signal carries an id: a matching
signal whose cwd is outside every window folder still opens, in the carried cwd, and still never
takes focus (asserted as an invariant by TS-01-21). On the worker side the amendment lands on D103's
deliverability read, which becomes routing-aware rather than a bare subscriber count
([localhost-subpath.md](../../worker/docs/api/localhost-subpath.md)); D103 still owns the channel
itself.

**Both empty cases open, and that asymmetry is deliberate** — the same fail-open reasoning as the
`mode` filter above. A signal with **no** window id (from Telegram, or `kc` in a plain pod shell)
opens in **every** window, exactly as before routing existed. And a window whose mint or injection
failed keeps **both** halves consistent: it declares nothing *and* filters nothing, so it opens
everything. Opening too much is the pre-routing behaviour; opening nothing would be a silent total
regression of session restore. The two halves must fail open together — a window that filters but
does not declare, or declares but does not filter, puts `kc`'s report and reality back out of step.

**The restore path is unaffected.** `planRestore` works from the worker's session list, not from
signals; there is no window id on a restore and none is invented. Restore stays folder-scoped.

> **Live-verification only (LV-01).** Two premises this design rests on are VS Code runtime
> behaviour that **cannot** be asserted from this repo and are not covered by the unit tests: that
> each window runs its own extension host, and that the variable it injects reaches *only* its own
> terminals. Both need the operator's live check, and the minted id is written to the output
> channel so it can be read back during it. Three legs:
>
> 1. **Two windows, one env.** Echo `KUBECODER_VSCODE_WINDOW_ID` in a terminal in each — two
>    different values is the whole premise; one shared value, or an empty one, refutes it.
> 2. **Create and reconnect.** Start a session from one window, and separately reconnect to an
>    existing one (bare `kc session` → Reconnect → Enter). Both must open a panel in that window
>    only. Reconnect is the leg most easily missed and the flow most exercised — it goes through a
>    *different* worker emitter than create, and a create-only check leaves it unverified.
> 3. **Reload one window**, then re-run `kc session` from a terminal that **predates** the reload.
>    `EnvironmentVariableCollection` applies to newly created terminals, so what a revived terminal
>    carries — the previous activation's id, or none at all — is itself runtime behaviour this repo
>    cannot settle, which is exactly why it belongs here. Either outcome is benign, and which one
>    occurs is what this leg establishes: a **stale** id no live window declares reports
>    not-deliverable, so `kc` attaches in place rather than announcing a panel that never appears;
>    **no** id opens in every window. What must *not* happen is a session that opens nowhere while
>    `kc` reports success — that is the failure routing-aware deliverability exists to remove.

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

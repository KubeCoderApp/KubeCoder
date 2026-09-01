# How a panel opens, and how it is identified (D169)

The [boot restore](restore-flow.md), the [live SSE path](open-session-events.md) and the desktop
extension's session attach (below) all *create* a **session panel** through a single helper,
`openPanel(panel)` in `extension.ts`. There is one create path for that kind of panel, and it does
three things: the identity-keyed dedup re-read, the transient `createTerminal`, and the reveal.

A session panel is one of the extension's **two** kinds of terminal. The other is the command panel
**KubeCoder: Start Claude Session** opens ([palette-commands.md](palette-commands.md)). It uses the
launch topology described below, so leaving the session closes its tab; what it cannot do is carry
its session's name at create time, so its identity arrives afterwards instead
([launch-id-channel.md](launch-id-channel.md)). The `kc project` verbs open no terminal of their own
at all — they run as VS Code tasks, whose terminal the host owns.

## The launch topology

The attach is the terminal's **own process**. Each descriptor carries an executable and an argument
vector — `shellPath: "kc"`, `shellArgs: ["session", "attach", "<name>"]` — and
`buildTerminalOptions` hands both to `createTerminal`, so the panel's process is
`kc session attach <name>` itself. **No shell is created**, and nothing is typed into one. There is
no step between the create and the reveal: the panel comes up already attached.

Three properties follow, and they are why the design is worth stating:

- **The tab shows Claude Code's live title.** The options carry no `name`.
  `TerminalOptions.name` is documented as "A human-readable string which will be used to represent
  the terminal in the UI" — a *static* title, which would pin the tab to the tmux session name
  instead of the OSC title Claude Code sets and tmux propagates. That the title actually lands on
  the tab — rather than only in `${sequence}`, leaving `terminal.integrated.tabs.title`'s default
  `${process}` to render `kc` — is **operator-attested on a live env** (2026-07-25); the extension
  pins no such setting, and none needs pinning. The panel's identity travels in the `env` block
  instead, which is exactly why the dedup guard below cannot read the displayed name.
- **Nothing reaches `~/.bash_history`.** A launched process has no shell to record it.
- **The pane dies with the attach.** `kc session attach` `syscall.Exec`s into `tmux attach`
  (`worker/internal/sessioncli/seams.go`), so the pane's process *becomes* the tmux client; when it
  exits, the terminal's process has exited and VS Code disposes the pane rather than leaving a dead
  shell behind. This is structural — there is no shell wrapper that could survive the attach, and so
  nothing for a shell `exec` builtin to do. It is also **operator-attested on a live env**
  (2026-07-25): killing a session's tmux closes its panel immediately. The attestation matters
  because this is what keeps the dedup guard below honest — no dead pane lingers in
  `vscode.window.terminals` to match a later re-open and suppress it forever. A VS Code **task**
  terminal is a different path with its own close semantics — outliving its command is the whole
  point of the one the `kc project` verbs run in — and no session panel is one. The equality runs
  the other way too, and a second feature rests on it: because the pane's process *is* the tmux
  client, `Terminal.processId` is the client's pid, which is what this window claims when it reports
  its viewers ([viewer-presence.md](viewer-presence.md)) — and what makes a worker-side detach close
  the panel.

`kc session attach` needs nothing a shell would have set up: it reads **no** environment variables,
it is cwd-independent, and its failure exits (`2` wrong positional count, `3` the session never
appeared inside its 10s poll window, `1` anything else) reach the pane as the process's own exit
status with its stderr on the same PTY. The subcommand itself is owned by the worker —
`worker/docs/sessions/attach.md`.

`kc` is deliberately a **bare name resolved off `PATH`**, not an absolute path. The controller sets
`PATH` as a pod-spec env entry on the dev container, leading with `/opt/kubecoder/bin`, so the
kubelet has it in place before any process in the container starts and it is inherited down to the
VS Code server's terminals. `/opt/kubecoder` is the controller-owned `WORKER_MOUNT_ROOT` whose
derived uses are kept in one place; hard-coding it here would add a use outside that guarantee.

The session name reaches the process as its **own argv element**, never interpolated into a command
string, so no word-splitting or quoting layer sits between the planner and tmux.

## The panel identity

Every guard — the per-create re-read and the two dedup steps inside `planRestore` / `planOpen` —
keys on an **injected identity**, never on the terminal's displayed name. Each panel is created
carrying `KUBECODER_VSCODE_SESSION_NAME=<session>` in its `env` block (`buildTerminalOptions`), and
the guards read it straight back off `Terminal.creationOptions` (`sessionNameOfTerminal`). One
function is that identity, `openSessionName(terminal)`: `openSessionNames` maps it over the live
terminals for the guards and `openSessionPanel` finds on it for the attach below, so nothing can
disagree about what is already open, or about which panel a session has.

The typings describe `creationOptions` as "The object used to initialize the terminal", useful "for
example to detecting … when the terminal was not launched by this extension" — the options **as
passed**. Nothing that retitles the tab later can move it. `Terminal.name` is the opposite kind of
value: a display string the UI owns and Claude rewrites, whose stability the typings never promise.

The stake is why this is not cosmetic. A guard that stops matching does not fail loudly — it opens a
**second** panel onto the same tmux session, attaching a second tmux client, on every later restore
or open-session signal.

A terminal carrying no injected name reads as `''`, and a panel descriptor's name is always
non-empty, so `''` can never collide with a real session: no unlabelled terminal is ever mistaken for
a session panel, nor a session panel for one.

A panel opened before its session is named cannot take its identity this way, and the Start Claude
Session panel is that case: it carries a launch id at create time and its session's name is recorded
against that id when the panel's own `kc` reports it, which puts it in the same `openSessionNames`
list ([launch-id-channel.md](launch-id-channel.md)). One panel, one route — a terminal is never
identified by both.

The identity is in-memory and per-activation, and needs to be nothing more — panels are transient,
so after a reload there are none of ours left to recognise.

## Two members that are load-bearing by their absence

- **No `name`**, per the launch topology above.
- **No `strictEnv`.** The `env` block is deliberately **additive**. Setting `strictEnv` would make
  the terminal use the object exactly as given and so suppress the `KUBECODER_VSCODE_WINDOW_ID` that
  routing injects through the extension's `EnvironmentVariableCollection` — silently undoing the
  routing for precisely the terminals this identity is added to.

## Transience and focus

Each panel is created **transient** (`isTransient: true`). This opts the terminal out of VS Code's
own terminal persistence, so VS Code does not revive it as a dead shell across a window reload. That
makes the extension the **sole opener** of session panels: it reopens exactly the currently-live
sessions, freshly attached, by construction.

`openPanel` re-reads the live `vscode.window.terminals` set immediately before each create and skips
(and logs) a session already open — a cheap complement to the restore loop's serialization that also
catches a terminal the host opened between snapshot and create.

`show(false)` focuses; `show(true)` reveals without stealing focus. On a create the descriptor
decides: the restore path sets `takeFocus` on index 0 alone, the SSE path never, and the attach
below always. The attach's already-open branch calls `show(false)` on the standing panel itself,
with no descriptor in between.

## The third caller — the desktop extension's attach

`kubecoder.openSessionPanel` is a contributed command with no palette entry (`when: false`, since a
command that needs an argument has none at F1). Its caller is the **desktop** extension: both
extensions run in one window and a window has one command registry across its two extension hosts,
so a `ui` extension's `executeCommand` reaches this registration and VS Code routes the call across
the hosts ([vscode-desktop/docs/sessions.md](../../vscode-desktop/docs/sessions.md)).

It takes the session's **name and nothing else**. The cwd is resolved here, off the worker's own
localhost list, so no caller can ask for a panel in a folder its session does not run in.

`planAttach` is its decision, and it is `planRestore`'s checks minus the two that belong to a
restore — no workspace-folder scoping (the operator picked this session, wherever it runs, which is
`planOpen`'s reason too) and no ordering, since one name yields at most one panel. What stays is the
well-formed check, the running check and the headless exclusion: a headless session has no tmux to
attach, ever, so attaching its name would poll for a session that cannot appear and leave a dead
panel.

**A session that already has a panel is answered with that panel.** The attach finds it by the
same identity the guards key on and calls `show(false)` on it — one host call that reveals the
terminal panel the operator may have hidden and focuses that tab within it. Nothing is created and
`openPanel` is never reached: the press names one session in this window, so the panel that session
already has is what it asked for.

Revealing on an already-open panel is this path's alone. `openPanel`'s other two callers keep the
skip, so neither the restore loop nor the SSE path pulls a hidden terminal panel back open behind an
async event for a session the window already has. A **create** still reveals on every path, since
`openPanel` ends in `show(!takeFocus)` — an SSE-driven open of a new panel appears immediately, as
[open-session-events.md](open-session-events.md) intends.

Two deliberate choices:

- **No name dedup in the plan.** `planAttach` carries none: the standing-panel lookup answers the
  already-open case before a create is considered, and `openPanel`'s own live re-read stays the
  guard behind it.
- **`takeFocus` is true**, unlike `planOpen`'s. The press that reaches here is in this window and
  names this panel, so there is no other work for it to yank focus from.

A name the worker's list does not carry as a running interactive session opens nothing and says so
in the output channel. The read behind it settles to an empty list on every failure mode, and
neither it nor this rejects — so an attach that opens nothing is silent to its caller.

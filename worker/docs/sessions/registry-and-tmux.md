# The session registry & tmux

The worker tracks multiple Claude sessions per env and restores them all on restart (D069). The
registry is the durable record; tmux is where the sessions actually run.

## Where state lives — the private state dir

The registry is the **sole durable occupant** of the worker's private state directory, a **fixed
literal path** `/var/lib/kubecoder-worker` (`session.RegistryPath`) — **not** under the shared `/work`
workspace and **not** read from any env var. The controller provisions, chowns, and mounts the per-env
`<env-id>/state` directory there; the worker treats the path as a fixed cross-half contract. Keeping
the state daemon-private means it is reachable by other components only through the worker's documented
endpoints (`GET /status`), never by an off-disk read.

- **`runtime-state.json`** — the registry of `SessionEntry`s (name, session id, cwd, last-activity,
  status). The **worker is the sole reader/writer**, persisting it atomically (temp + rename) so a
  reader or the monitor never sees a partial file; a missing/malformed file reads as "no sessions yet."

There are **no marker files**. Instead, Claude's `SessionStart` hook POSTs a started-session **report**
to the worker's localhost endpoint (see [../setup/claude-launch.md](../setup/claude-launch.md) and
[../api/localhost-subpath.md](../api/localhost-subpath.md)). The daemon holds the report in memory (a
`session.ReportHolder` keyed by `$KUBECODER_SESSION_NAME`) and **folds** its authoritative session id +
last-activity + cwd into the registry under its own write (`FoldReport`), **regardless of report
arrival order** (before or after the manager's own launch/restore bookkeeping). Folding the report's
absolute cwd lets a row track a mid-session `cd` and self-heal on a registry rebuild (the cwd is folded
verbatim, never re-joined). The report's `resumedFrom` stays in the holder (the registry has no
`resumedFrom` field) and feeds the `/status` claudeCode projection; it is intentionally not persisted
across restarts (it self-heals when the resumed session's hook re-fires).

## Naming & the manager

`session.Manager` (`internal/session/manager.go`) is the single reusable seam over the registry,
serialising every read-modify-write behind one mutex (handlers, the monitor, the SIGTERM handler, and
the restore step all mutate it), so the state machine is race-free. Its primitives are reused by both
surface ③ and the MCP `clear` tool:

**Every mutation funnels through one writer, `Manager.write`** — which is therefore also the single
place a failed persist is *observed*. On success it fires the status-changed freshness poke (never on
failure, WK-08); on failure it emits **exactly one** `slog.Error` — `failed to persist session
registry` — carrying the **registry path**, the error, and the caller's `op` (`launch` / `stop` /
`reap` / `restore` / `fold-report` / `sigterm-flip`) and `name`, then returns the error unchanged.
**No caller of `write` logs the write failure itself**: a caller-side log would double-log it, and a
caller that forgot one would be silent — which is exactly how a state-dir `EACCES` reached prd as a
bare 500 with nothing in the console (#197/#198). A new registry mutation gets this observability for
free by going through `write`.

That rule is about *the registry write*, not about the console as a whole. A failure that also fails
an enclosing operation still gets that operation's own, differently-framed record — a restore-time
write failure prints `failed to persist session registry` **and** `setup step failed` (`step`
`launch-claude`), because `setupstate.RunSetup` records every failing step. That second line is the
step's record, not a second log of the write, and it stays.

- **Names** are auto-assigned lowest-free in the `claude`, `claude-2`, `claude-3`, … scheme. That
  scheme is now **shared across both session kinds** (tmux + headless, D149): `session.NameAuthority`
  allocates the lowest-free name over the **union** of the durable tmux rows and the live headless set
  under one lock (`LowestFreeNameOver`), so a headless create and a tmux start never collide, and a
  `{name}` op dispatches to whichever kind owns it. See
  [headless-engine.md](headless-engine.md) for the authority and the headless kind.
- **Start** launches a fresh session in the resolved cwd and persists the entry **optimistically** —
  as soon as tmux has spawned Claude, without waiting out the survival poll (D157, the create path's
  optimistic open: see [../setup/claude-launch.md](../setup/claude-launch.md)). A failing spawn still
  persists nothing and emits nothing; a session that spawns and then dies is reaped by the background
  watch. It allocates its name through the cross-kind `NameAuthority` (over the union of the durable
  rows **and** the live headless set), so a tmux start and a headless create never collide; the
  reservation is released once the row persists (the durable read then covers it). The row is seeded
  **before** the hook report lands, so its session id starts empty and fills in on the fold.
- **Status** returns the interactive half of the unified status snapshot (`StatusSnapshot`, mode
  `interactive`), whose **`attached`** field comes from **daemon-side tmux-attach detection**
  (`session.AttachedTmuxSessions` → `tmux list-clients -F '#{client_session}'`, reached through the
  launcher's injectable `TmuxAttached` seam, mirroring `TmuxAlive`). The cross-kind Drive coordinator
  (`internal/drive`) dispatches a `{name}` status/end to this manager or to the headless engine by
  which kind owns the name, and merges both kinds into the unified `GET /sessions` list.
- **Clear** kills and relaunches under the **same name in the same recorded cwd** with a new id —
  leaving exactly one fresh session in the slot.
- **Stop** kills the tmux session and removes the entry; idempotent (an unknown name is a no-op → 204).
- **RestoreAll** restores every entry on boot (the `launch-claude` step): skip-if-alive, resume→
  fresh-fallback keeping the slot, force `running`. An empty registry seeds exactly one fresh
  `claude` **only when `claudeCode.autoStart`** is set; otherwise it seeds nothing and the step still
  completes (the env stays Ready with no sessions). Restoring an existing registry is unaffected by
  the gate.

## Exact-match tmux targeting

Every tmux `-t` site (has-session, kill, attach) uses `TmuxTarget(name)` = `"=" + name`. The leading
`=` disables tmux's prefix matching, so an op on `claude` never accidentally crosses `claude-2` (#39).
This single helper is shared by the manager and the attach CLI.

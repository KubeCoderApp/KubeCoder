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
the restore step all mutate it), so the state machine is race-free. `ListLocal`/`Get`'s best-effort
transcript-summary enrichment is the one exception: the registry snapshot (plus each entry's live
tmux-derived view) is built under the mutex, but the summarizer's own transcript file read runs with
the mutex **released**, so a slow/hung transcript read never blocks Start/Stop/Clear/the reaper/the
SIGTERM flip behind it. Its primitives are reused by both surface ③ and the MCP `clear` tool:

- **Names** are auto-assigned lowest-free in the `claude`, `claude-2`, `claude-3`, … scheme.
- **Start** launches a fresh session in the resolved cwd and persists the entry **only after** the
  survival poll passes (no transient entry on a failed launch).
- **Clear** kills and relaunches under the **same name in the same recorded cwd** with a new id —
  leaving exactly one fresh session in the slot.
- **Stop** kills the tmux session and removes the entry; idempotent (an unknown name is a no-op → 204).
- **RestoreAll** restores every entry on boot (the `launch-claude` step): skip-if-alive, resume→
  fresh-fallback keeping the slot, force `running`. An empty registry seeds exactly one fresh
  `claude` **only when `claudeCode.autoStart`** is set; otherwise it seeds nothing and the step still
  completes (the env stays Ready with no sessions). Restoring an existing registry is unaffected by
  the gate.

## Exact-match tmux targeting

Every tmux `-t` site (has-session, kill, attach, and the launch-time title-passthrough `set-option`
calls, WK-02/#99) uses `TmuxTarget(name)` = `"=" + name`. The leading `=` disables tmux's prefix
matching, so an op on `claude` never accidentally crosses `claude-2` (#39). This single helper is
shared by the manager, the attach CLI, and `BuildClaudeCommand` (see
[../setup/claude-launch.md](../setup/claude-launch.md)).

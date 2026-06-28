# The session registry & tmux

The worker tracks multiple Claude sessions per env and restores them all on restart (D069). The
registry is the durable record; tmux is where the sessions actually run.

## Where state lives — and why under /work

Both files live under the per-env `/work/.kubecoder`, **not** under `~/.claude`, because the home is
shared across all env pods (D061/D056) — two envs would otherwise clobber each other's resume ids:

- **`runtime-state.json`** (`session.RegistryPath`) — the registry of `SessionEntry`s (name, session
  id, cwd, last-activity, status). Renamed from the older `session.json` to a generic name so it can
  carry future non-Claude runtime state (D070). The **worker is the sole writer**, persisting it
  atomically (temp + rename) so a reader or the monitor never sees a partial file; a missing/malformed
  file reads as "no sessions yet."
- **Per-session markers** (`session.MarkerDir`) — one small JSON file per session name, written by
  Claude's `SessionStart` hook (see [../setup/claude-launch.md](../setup/claude-launch.md)), keyed by
  `$KUBECODER_SESSION_NAME`. The hook writes a marker; the worker **folds** the marker's authoritative
  session id + last-activity + cwd into the registry under its own write (`FoldMarker`). Folding the
  marker's absolute cwd lets a row track a mid-session `cd` and self-heal on a registry rebuild (the
  cwd is folded verbatim, never re-joined).

## Naming & the manager

`session.Manager` (`internal/session/manager.go`) is the single reusable seam over the registry,
serialising every read-modify-write behind one mutex (handlers, the monitor, the SIGTERM handler, and
the restore step all mutate it), so the state machine is race-free. Its primitives are reused by both
surface ③ and the MCP `clear` tool:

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

Every tmux `-t` site (has-session, kill, attach) uses `TmuxTarget(name)` = `"=" + name`. The leading
`=` disables tmux's prefix matching, so an op on `claude` never accidentally crosses `claude-2` (#39).
This single helper is shared by the manager and the attach CLI.

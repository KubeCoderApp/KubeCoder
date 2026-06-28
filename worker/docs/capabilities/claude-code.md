# The claude-code capability

A **read-only** capability that reports the in-pod Claude's status. `capability.ClaudeCode`
(`internal/capability/claudecode.go`) represents the multi-session model as a single
`ClaudeCodeStatus`, derived from the boot `claude` registry entry, that session's live tmux liveness,
and the in-memory started-session report holder.

- `enabled` is **hardcoded true** — it is not derived from liveness or session state.
- `sessionState` is `running` when the boot `claude` tmux session is alive, else `stopped`.
- `sessionId`, `lastActivityAt`, and `tmuxSession` are **guarded pointer sets** — populated only when
  actually present, so a fresh boot session emits no empty-string id and no `0001-01-01` zero instant.
- `resumedFrom` is read from the **report holder** (`session.ReportHolder`, fed by the SessionStart
  hook's report — the `SessionEntry` has no `resumedFrom` field), present only when that session was
  actually resumed. It is held in memory, not persisted: across a restart it is absent until the
  resumed session's hook re-fires (it self-heals).

This capability is the single-session view surfaced on `/status` and `/capabilities/claude-code`; the
full multi-session picture is the session list (see
[../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md)).

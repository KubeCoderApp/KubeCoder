# The claude-code capability

A **read-only** capability that reports the in-pod Claude's status. `capability.ClaudeCode`
(`internal/capability/claudecode.go`) represents the multi-session model as a single
`ClaudeCodeStatus`, derived from the boot `claude` registry entry, that session's live tmux liveness,
and its per-name marker.

- `enabled` is **hardcoded true** — it is not derived from liveness or session state.
- `sessionState` is `running` when the boot `claude` tmux session is alive, else `stopped`.
- `sessionId`, `lastActivityAt`, and `tmuxSession` are **guarded pointer sets** — populated only when
  actually present, so a fresh boot session emits no empty-string id and no `0001-01-01` zero instant.
- `resumedFrom` is read straight from the boot session's marker (the `SessionEntry` has no
  `resumedFrom` field), present only when that session was actually resumed.

This capability is the single-session view surfaced on `/status` and `/capabilities/claude-code`; the
full multi-session picture is the session list (see
[../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md)).

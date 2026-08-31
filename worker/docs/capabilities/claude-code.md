# The claude-code capability

A **read-only** capability that reports the **boot `claude` session's** status and nothing else.
`capability.ClaudeCode` (`internal/capability/claudecode.go`) derives a single `ClaudeCodeStatus`
from the boot `claude` registry entry, that session's live tmux liveness, and the in-memory
started-session report holder.

- `enabled` is **hardcoded true** — it is not derived from liveness or session state.
- `sessionState` is `running` when the boot `claude` tmux session is alive, else `stopped`.
- `sessionId`, `lastActivityAt`, and `tmuxSession` are **guarded pointer sets** — populated only when
  actually present, so a fresh boot session emits no empty-string id and no `0001-01-01` zero instant.
- `lastActivityAt` is **when the boot session's last message landed**, derived from the **message
  records** in that session's transcript through the shared `session.DeriveLastActivity` — the
  **same** derivation the session list and the status snapshot use, not a second copy (this
  capability reads the registry directly rather than through the `session.Manager`, so sharing the
  function is what keeps the field meaning one thing everywhere; it is also what got this surface the
  mtime fix for free). The entry's **stored** timestamp is the **fallback**, used when no last-message
  instant is resolvable (an id the hook has not reported yet, an absent/unreadable file, or a read
  window holding no timestamped record — see
  [../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md#the-last-activity-derivation)). The
  guard is applied to the **derived** value, so a boot session with neither a transcript nor a stored
  timestamp still emits nothing. Taking no manager lock, it has no off-the-mutex hazard to observe.
- `resumedFrom` is read from the **report holder** (`session.ReportHolder`, fed by the SessionStart
  hook's report — the `SessionEntry` has no `resumedFrom` field), present only when that session was
  actually resumed. It is held in memory, not persisted: across a restart it is absent until the
  resumed session's hook re-fires (it self-heals).

The interface is a **single `Status()` method** — no `Enabled()`, no lifecycle, nothing to start or
stop — and it is surfaced on exactly one route, `GET /status`. There is no `/capabilities/claude-code`
route; it is the only capability without one.

This is the single-session view, and it sits on `/status` **beside** the full multi-session picture
rather than standing in for it: the same document carries the env's whole cross-kind session set
([../api/surface-3.md](../api/surface-3.md#get-status-carries-the-session-set)). A consumer that wants
"what sessions exist" reads that set; `sessionState` answers only whether the boot session's tmux is
alive.

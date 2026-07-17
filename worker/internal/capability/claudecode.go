// Package capability holds the worker's capability handlers: the report-only claude-code
// status and the code-tunnel state machine.
package capability

import (
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// ClaudeCode is the claude-code capability (read-only). It represents the multi-session model
// as a single ClaudeCodeStatus, derived from the boot `claude` registry entry + that session's
// live tmux liveness + the in-memory started-session report holder. `enabled` is hardcoded true
// — it is NOT derived from liveness or session state.
type ClaudeCode struct {
	cfg    *config.Config
	holder *session.ReportHolder
}

// NewClaudeCode builds a ClaudeCode capability for the given config and the shared report holder.
// The holder is the SAME instance main.go threads into the session manager — it carries the boot
// session's resumedFrom for the status derivation.
func NewClaudeCode(cfg *config.Config, holder *session.ReportHolder) *ClaudeCode {
	return &ClaudeCode{cfg: cfg, holder: holder}
}

// Status reports the current claude-code session state from the boot `claude` registry entry
// + live tmux. A zero entry lastActivityAt maps to nil/absent and an empty entry sessionId
// maps to nil/absent on ClaudeCodeStatus (mirroring the guarded set: only set the pointer when
// present), so a fresh boot session emits no 0001-01-01 instant and no empty-string id.
// ResumedFrom is read from the report holder (SessionEntry has no resumedFrom), present only when
// the boot session's hook reported a resume.
//
// lastActivityAt is DERIVED from the boot session's transcript message RECORDS (never the file's
// mtime — see session.DeriveLastActivity) through the same
// session.DeriveLastActivity every other surface uses, with the entry's stored timestamp as the
// fallback — this capability reads the registry directly rather than through the manager, so it
// must share the derivation, not re-implement it. It takes no manager lock, so it has no WK-08
// hazard. The guarded set is applied to the DERIVED value: a boot session with neither a transcript
// nor a stored timestamp still emits no 0001-01-01.
func (c *ClaudeCode) Status() contracts.ClaudeCodeStatus {
	status := contracts.ClaudeCodeStatus{
		Enabled:      true,
		SessionState: "stopped",
	}

	entry, ok := bootEntry()
	if !ok {
		return status
	}

	if session.TmuxSessionAlive(session.TmuxSession) {
		status.SessionState = "running"
		tmux := session.TmuxSession
		status.TmuxSession = &tmux
	}
	if entry.SessionId != "" {
		id := entry.SessionId
		status.SessionId = &id
	}
	if ts := session.DeriveLastActivity(c.cfg.Home, entry.SessionId, entry.Cwd, entry.LastActivityAt); !ts.IsZero() {
		status.LastActivityAt = &ts
	}
	if from := c.holder.ResumedFrom(session.TmuxSession); from != "" {
		status.ResumedFrom = &from
	}
	return status
}

// bootEntry returns the boot `claude` registry entry and whether it exists.
func bootEntry() (contracts.SessionEntry, bool) {
	state := session.ReadRegistry()
	for _, s := range state.Sessions {
		if s.Name == session.TmuxSession {
			return s, true
		}
	}
	return contracts.SessionEntry{}, false
}

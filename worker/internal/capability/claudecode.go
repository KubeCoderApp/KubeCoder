// Package capability holds the worker's capability handlers: the report-only claude-code
// status and the code-tunnel state machine.
package capability

import (
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// ClaudeCode is the claude-code capability (read-only in the MVP). It reports session state
// from the per-env session record + tmux liveness. `enabled` is hardcoded true — it is NOT
// derived from liveness or session state.
type ClaudeCode struct {
	cfg *config.Config
}

// NewClaudeCode builds a ClaudeCode capability for the given config.
func NewClaudeCode(cfg *config.Config) *ClaudeCode {
	return &ClaudeCode{cfg: cfg}
}

// Status reports the current claude-code session state.
func (c *ClaudeCode) Status() contracts.ClaudeCodeStatus {
	rec := session.ReadRecord(c.cfg.WorkRoot)
	alive := session.TmuxSessionAlive(session.TmuxSession)

	status := contracts.ClaudeCodeStatus{
		Enabled:      true,
		SessionState: "stopped",
	}
	if alive {
		status.SessionState = "running"
		tmux := session.TmuxSession
		status.TmuxSession = &tmux
	}
	if rec.SessionId != "" {
		id := rec.SessionId
		status.SessionId = &id
	}
	if rec.ResumedFrom != "" {
		from := rec.ResumedFrom
		status.ResumedFrom = &from
	}
	if rec.LastActivityAt != "" {
		if ts, err := time.Parse(time.RFC3339, rec.LastActivityAt); err == nil {
			status.LastActivityAt = &ts
		}
	}
	return status
}

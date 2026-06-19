// Package runtime is the wired-together worker runtime: config, the setup state machine,
// and the capability handlers. Built once at startup and shared by the server, the setup
// goroutine, and the status writer.
//
// Capabilities are consumed through interfaces so the HTTP/status layers stay decoupled
// from their concrete (subprocess-touching) implementations and tests can inject fakes.
package runtime

import (
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
)

// ClaudeCode is the report-only claude-code capability surface.
type ClaudeCode interface {
	Status() contracts.ClaudeCodeStatus
}

// CodeTunnel is the code-tunnel capability surface.
type CodeTunnel interface {
	Enabled() bool
	Status() contracts.TunnelStatus
	Start() contracts.TunnelStatus
	Stop()
}

// Runtime holds the resolved config and the capability handlers, plus the setup state
// (assigned once the step list is known).
type Runtime struct {
	Config     *config.Config
	ClaudeCode ClaudeCode
	CodeTunnel CodeTunnel
	SetupState *setupstate.SetupState
}

// New builds a Runtime from its config + capabilities. SetupState is set later by the
// entrypoint once the step list is known.
func New(cfg *config.Config, claudeCode ClaudeCode, codeTunnel CodeTunnel) *Runtime {
	return &Runtime{
		Config:     cfg,
		ClaudeCode: claudeCode,
		CodeTunnel: codeTunnel,
	}
}

// SetupReport returns the current setup snapshot, falling back to a not-ready report when
// the setup state has not been wired yet (should not happen once serving).
func (r *Runtime) SetupReport() contracts.ReadyzReport {
	if r.SetupState == nil {
		return contracts.ReadyzReport{Ready: false, Phase: setupstate.PhaseSettingUp}
	}
	return r.SetupState.Snapshot()
}

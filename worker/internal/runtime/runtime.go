// Package runtime is the wired-together worker runtime: config, the setup state machine,
// and the capability handlers. Built once at startup and shared by the server, the setup
// goroutine, and the status writer.
//
// Capabilities are consumed through interfaces so the HTTP/status layers stay decoupled
// from their concrete (subprocess-touching) implementations and tests can inject fakes.
package runtime

import (
	"context"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstatus"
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
	// RetainServer redirects the version-keyed VS Code server tree onto the persistent shared
	// home before the tunnel starts, so it survives pod restarts (D088).
	RetainServer() error
}

// Notifier is the notification-hub surface: the single seam shared by the MCP tool handlers
// (producers, via Forward) and the SSE notification endpoint (the subscriber registry, via
// Subscribe/Unsubscribe). Forward is best-effort — it fans out to connected subscribers and
// drops when none is connected (no buffering/replay this slice). Exposed as an interface so the
// HTTP/MCP layers stay decoupled from the concrete hub and tests inject a fake.
type Notifier interface {
	Forward(f contracts.AgentNotificationForward)
	Subscribe() chan contracts.AgentNotificationForward
	Unsubscribe(ch chan contracts.AgentNotificationForward)
	SubscriberCount() int
}

// Sessions is the registry-backed session-manager surface: the single reusable seam the
// server, the status writer, the launch-claude setup step, the monitor, and the SIGTERM
// handler all reach through (so tests inject a fake). Start/Clear return the affected
// session's identity; Clear on an unknown name returns the unknown-session sentinel
// (session.IsUnknownSession) which the server maps to 404; a non-surviving launch returns a
// plain error the server maps to 500.
//
// ListLocal + Get are the summary-enriched read paths the localhost sub-path (server.NewLocal)
// reaches. They are a DELIBERATE single-interface widening (split 2): rather than a second
// narrow localhost-only interface, the one Sessions interface carries them and the surface-③
// server.New simply NEVER calls them — so the surface-③ "summary-absent" boundary is preserved
// by server.New not calling them, not by interface segregation.
type Sessions interface {
	List() contracts.SessionListResponse
	ListLocal() contracts.SessionListResponse
	Get(name string) (contracts.SessionView, error)
	Start(cwd string) (contracts.SessionOpResult, error)
	Stop(name string) error
	Clear(name string) (contracts.SessionOpResult, error)
	RestoreAll() error
	FlipRunningToWasRunning() error
	RunMonitor(ctx context.Context)
}

// Runtime holds the resolved config and the capability handlers, plus the setup state
// (assigned once the step list is known) and the advisory setup-status holder (written by the
// background setup goroutine, read by the server + status writer).
type Runtime struct {
	Config      *config.Config
	ClaudeCode  ClaudeCode
	CodeTunnel  CodeTunnel
	Sessions    Sessions
	Notifier    Notifier
	SetupState  *setupstate.SetupState
	SetupStatus *setupstatus.Holder
}

// New builds a Runtime from its config + capabilities. SetupState is set later by the
// entrypoint once the step list is known; SetupStatus is initialised to an empty holder
// (Snapshot returns nil until the background setup goroutine publishes).
func New(cfg *config.Config, claudeCode ClaudeCode, codeTunnel CodeTunnel, sessions Sessions, notifier Notifier) *Runtime {
	return &Runtime{
		Config:      cfg,
		ClaudeCode:  claudeCode,
		CodeTunnel:  codeTunnel,
		Sessions:    sessions,
		Notifier:    notifier,
		SetupStatus: setupstatus.New(),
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

// SetupSnapshot returns a deep copy of the advisory setup status, or nil until the background
// setup goroutine has published one. Read by the server (/status) and the status writer.
func (r *Runtime) SetupSnapshot() *contracts.SetupStatus {
	if r.SetupStatus == nil {
		return nil
	}
	return r.SetupStatus.Snapshot()
}

// Package runtime is the wired-together worker runtime: config, the setup state machine,
// and the capability handlers. Built once at startup and shared by the server and the setup
// goroutine.
//
// Capabilities are consumed through interfaces so the HTTP/status layers stay decoupled
// from their concrete (subprocess-touching) implementations and tests can inject fakes.
package runtime

import (
	"context"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/opensession"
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
	// Unregister releases the durable dev-tunnel registration slot on clean shutdown by running
	// `code tunnel unregister` (D123). It is gated on Enabled() and is best-effort + bounded — it
	// is the LAST step of the graceful teardown and never blocks or fails the rest of it.
	Unregister()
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
	// ShutdownC returns the hub's shutdown-broadcast channel: the SSE notification handler selects
	// on it so a worker shutdown ends the parked stream promptly (http.Server.Shutdown does not
	// cancel in-flight request contexts). A nil channel blocks forever in select (never drains).
	ShutdownC() <-chan struct{}
}

// OpenSignaler is the OPEN-SESSION hub surface (D103): the seam shared by the session manager
// (producer, via Forward) and the localhost GET /local/sessions/events SSE handler (the subscriber
// registry, via Subscribe/Unsubscribe). It is DELIBERATELY DISTINCT from Notifier (WK-05) — a
// separate typed hub so an open-session signal never reaches a /notifications subscriber and a
// controller forward never reaches an open-session subscriber. Forward is best-effort (drops with no
// subscriber, never blocks); SubscriberCount reports deliverability at emit time (a non-atomic read,
// the accepted caveat). Exposed as an interface so the HTTP layer stays decoupled from the concrete
// hub and tests inject a fake.
type OpenSignaler interface {
	Forward(s opensession.Signal)
	Subscribe() chan opensession.Signal
	Unsubscribe(ch chan opensession.Signal)
	SubscriberCount() int
	// ShutdownC returns the hub's shutdown-broadcast channel: the open-events SSE handler selects on
	// it so a worker shutdown ends the parked stream promptly (parity with Notifier). A nil channel
	// blocks forever in select (never drains).
	ShutdownC() <-chan struct{}
}

// CwdLister is the launch-cwd discovery surface (D104): the seam both candidate endpoints
// (surface-③ GET /sessions/cwds and localhost GET /local/sessions/cwds) read through. Cwds returns
// the env's launch-cwd candidates — the folders carrying a tracked CLAUDE.md across the configured
// repo dirs, rendered /work-relative — from the discoverer's per-folder HEAD-keyed cache. Exposed
// as an interface so the HTTP layer stays decoupled from the concrete discoverer and tests inject a
// fake.
type CwdLister interface {
	Cwds() contracts.SessionCwdsResponse
}

// StartOutcome is the worker-internal result of a session create (Sessions.Start): the wire
// SessionOpResult the surface-③ POST /sessions returns verbatim, PLUS whether the open-session
// signal was deliverable (a subscriber connected at emit time) so the localhost create handler can
// report it to the CLI. Deliverable never reaches the controller — surface ③ writes only Result.
type StartOutcome struct {
	Result      contracts.SessionOpResult
	Deliverable bool
}

// SessionReport is the runtime-local value the localhost report handler builds from the decoded
// started-session report body and passes to Sessions.ReportStarted. It is declared in package
// runtime (NOT package session) because the Sessions interface lives here and session imports
// runtime — so the interface parameter cannot be session.Report without a cycle. The Manager
// translates this into its session-local session.Report for the holder/fold.
type SessionReport struct {
	Name           string
	SessionId      string
	Cwd            string
	Source         string
	ResumedFrom    string
	LastActivityAt string
}

// Sessions is the registry-backed session-manager surface: the single reusable seam the
// server, the launch-claude setup step, the monitor, and the SIGTERM handler all reach through
// (so tests inject a fake). Start/Clear return the affected session's identity; Clear on an
// unknown name returns the unknown-session sentinel (session.IsUnknownSession) which the server
// maps to 404; a non-surviving launch returns a plain error the server maps to 500.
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
	// Start creates a fresh session in cwd. It emits ONE open-session signal on success (unless
	// suppressEmit is set, the --attach path) carrying the assigned name + the recorded entry cwd,
	// and returns the wire result PLUS whether that signal was deliverable (D103). A non-surviving
	// launch returns a plain error (surface ③ / localhost map it to 500) with no emit.
	Start(cwd string, suppressEmit bool) (StartOutcome, error)
	Stop(name string) error
	Clear(name string) (contracts.SessionOpResult, error)
	// OpenExisting requests the extension open an EXISTING session by name (signal-only — creates no
	// session): it emits one open-session signal carrying the name + the registry's recorded cwd and
	// returns whether the signal was deliverable. An unknown name returns the unknown-session
	// sentinel (session.IsUnknownSession) which the server maps to 404, and emits NO signal.
	OpenExisting(name string) (deliverable bool, err error)
	// ReportStarted folds a started-session report (the SessionStart hook's loopback POST) into the
	// registry / report holder under the manager mutex, arrival-order-independently: it stores the
	// report (incl. resumedFrom for the status derivation) and, if the named registry entry already
	// exists, folds the authoritative sessionId/cwd/lastActivityAt into it immediately. A report for
	// a name with no entry yet is held until the launch/restore step folds it post-survival.
	ReportStarted(report SessionReport)
	RestoreAll() error
	FlipRunningToWasRunning() error
	RunMonitor(ctx context.Context)
}

// Runtime holds the resolved config and the capability handlers, plus the setup state
// (assigned once the step list is known) and the advisory setup-status holder (written by the
// background setup goroutine, read by the server for GET /status).
type Runtime struct {
	Config      *config.Config
	ClaudeCode  ClaudeCode
	CodeTunnel  CodeTunnel
	Sessions    Sessions
	Notifier    Notifier
	OpenSession OpenSignaler
	Cwds        CwdLister
	SetupState  *setupstate.SetupState
	SetupStatus *setupstatus.Holder
}

// New builds a Runtime from its config + capabilities. SetupState is set later by the
// entrypoint once the step list is known; SetupStatus is initialised to an empty holder
// (Snapshot returns nil until the background setup goroutine publishes).
func New(cfg *config.Config, claudeCode ClaudeCode, codeTunnel CodeTunnel, sessions Sessions, notifier Notifier, openSession OpenSignaler, cwds CwdLister) *Runtime {
	return &Runtime{
		Config:      cfg,
		ClaudeCode:  claudeCode,
		CodeTunnel:  codeTunnel,
		Sessions:    sessions,
		Notifier:    notifier,
		OpenSession: openSession,
		Cwds:        cwds,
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
// setup goroutine has published one. Read by the server for GET /status.
func (r *Runtime) SetupSnapshot() *contracts.SetupStatus {
	if r.SetupStatus == nil {
		return nil
	}
	return r.SetupStatus.Snapshot()
}

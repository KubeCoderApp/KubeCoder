// Package runtime is the wired-together worker runtime: config, the setup state machine,
// and the capability handlers. Built once at startup and shared by the server and the setup
// goroutine.
//
// Capabilities are consumed through interfaces so the HTTP/status layers stay decoupled
// from their concrete (subprocess-touching) implementations and tests can inject fakes.
package runtime

import (
	"context"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/opensession"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstate"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstatus"
)

// CodeTunnel is the code-tunnel capability surface.
type CodeTunnel interface {
	Enabled() bool
	Status() contracts.TunnelStatus
	Start() contracts.TunnelStatus
	Stop()
	// RetainServer redirects the version-keyed VS Code server tree onto this env's own
	// persistent retention dir before the tunnel starts, so it survives pod restarts (D088).
	RetainServer() error
}

// Sshd is the sshd capability surface: the read-only status and the controller's host-identity
// push. There is DELIBERATELY no start/stop pair — the capability is deployment-wide, so the worker
// supervises the daemon for the pod's life and nothing on any surface starts or stops it.
type Sshd interface {
	Enabled() bool
	Status() contracts.SshdStatus
	// SetHostIdentity writes the pushed key (and its certificate, when the controller holds one) and
	// brings the running daemon onto it. An error is the all-or-nothing rejection the route maps to
	// 500: the previous identity is still in place.
	SetHostIdentity(contracts.SshdHostIdentity) error
}

// Editor is the web editor's surface: its read-only status and the environment's editor token its
// gate checks. Like sshd it has no start/stop pair — the worker runs it in every environment for the
// pod's life.
type Editor interface {
	Status() contracts.EditorStatus
	// Token is the editor token the supervisor last read or made; false until it has one.
	Token() (string, bool)
}

// Https is the surface of the worker's HTTPS for the environment's ports: the read-only status and
// the controller's certificate push. Like sshd it has no start/stop pair.
type Https interface {
	// Enabled reports whether the environment has a port whose HTTPS the worker ends.
	Enabled() bool
	Status() contracts.HttpsStatus
	// SetCertificate takes the pushed certificate and its key. An error is the all-or-nothing
	// rejection the route maps to 500: the previous certificate is still in place.
	SetCertificate(contracts.HttpsCertificate) error
}

// Notifier is the notification-hub surface: the single seam shared by the MCP tool handlers
// (producers, via Forward) and the SSE notification endpoint (the subscriber registry, via
// Subscribe/Unsubscribe). Forward is best-effort — no buffering, no replay. Exposed as an
// interface so the HTTP/MCP layers stay decoupled from the concrete hub and tests inject a fake.
type Notifier interface {
	// Forward fans f out and returns how many subscribers enqueued it — zero when the value
	// reached nobody, whether because none was connected or because every buffer was full.
	Forward(f contracts.AgentNotificationForward) int
	Subscribe() chan contracts.AgentNotificationForward
	Unsubscribe(ch chan contracts.AgentNotificationForward)
	// SubscriberCount reports how many subscribers are connected. Observability only (the SSE
	// connect log) — deliverability comes from Forward's return, never from this.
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
// subscriber, never blocks) and BROADCASTS — it applies no routing. Deliverability at emit time is
// DeliverableCount, which counts only the subscribers that would ACCEPT the signal being emitted
// (opensession.Accepts); it is still a single non-blocking read, and still non-atomic with the
// fan-out (the accepted caveat, D103). Exposed as an interface so the HTTP layer stays decoupled
// from the concrete hub and tests inject a fake.
type OpenSignaler interface {
	Forward(s opensession.Signal)
	// Subscribe registers a subscriber DECLARING the VS Code window it speaks for (empty declares
	// none, i.e. accepts everything) and returns its channel.
	Subscribe(windowId string) chan opensession.Signal
	Unsubscribe(ch chan opensession.Signal)
	// DeliverableCount reports how many connected subscribers would accept s — the emit-time
	// deliverability read.
	DeliverableCount(s opensession.Signal) int
	// SubscriberCount reports how many subscribers are connected, whatever they declared. It is an
	// observability read (the SSE connect log) and is NOT deliverability.
	SubscriberCount() int
	// ShutdownC returns the hub's shutdown-broadcast channel: the open-events SSE handler selects on
	// it so a worker shutdown ends the parked stream promptly (parity with Notifier). A nil channel
	// blocks forever in select (never drains).
	ShutdownC() <-chan struct{}
}

// Projects is the env-wide project-command surface (slice 076): the seam the surface-③
// POST /projects/{verb} handler reaches through. The concrete impl (projects.Service) fans the
// single-repo `kc project` runner out over the env's repo dirs; the server maps its typed errors (projects.ErrUnknownVerb / ErrUnknownComponent → 404, a malformed
// manifest → 500). Exposed as an interface so the HTTP layer stays decoupled from projectcli and
// tests inject a fake.
type Projects interface {
	// Run runs `kc project <verb>` across the env's repos, selecting the optional component, and
	// returns the terse combined output + exit code. An unknown verb / component returns a 404
	// sentinel; a malformed manifest a plain error (→ 500); a command that runs but fails is a normal
	// result (ok=false), NOT an error.
	Run(verb string, project *string) (contracts.ProjectCommandResult, error)
}

// CwdLister is the launch-cwd discovery surface (D104): the seam the localhost
// GET /local/sessions/cwds reads through. Cwds returns the env's launch-cwd candidates — the
// folders carrying a tracked CLAUDE.md across the configured repo dirs and the other git repos one
// level under the work root, rendered /work-relative — from the discoverer's per-folder HEAD-keyed
// cache. Exposed as an interface so the HTTP layer stays decoupled from the concrete discoverer and
// tests inject a fake.
type CwdLister interface {
	Cwds() contracts.SessionCwdsResponse
}

// Viewers is the VS Code viewer-presence surface (slice 108): the seam the localhost
// POST /local/viewers handler records claims through. A connected window reports the tmux client
// PIDs of the session panels it currently has open; the worker keeps, per PID, when it was last
// claimed. Only the write side is an interface — the phantom-attach reaper reads the table the other
// way round (which adopted clients have gone silent) off the concrete session.ViewerPresence, so
// this carries exactly what the HTTP layer needs and tests inject a fake.
type Viewers interface {
	// Claim records one window's snapshot of the client PIDs it is showing, each claimed as of now.
	Claim(pids []int)
}

// EnvUse is the environment's use as the pod sees it, which GET /status carries as `activity`. The
// concrete impl is envuse.Monitor (wired in main.go).
type EnvUse interface {
	// Activity returns whether the environment is in use now and the newest instant it was.
	Activity() contracts.EnvActivity
}

// StartOutcome is the worker-internal result of a session create (Sessions.Start): the wire
// SessionOpResult the surface-③ POST /sessions returns verbatim, PLUS whether the open-session
// signal was deliverable (a connected subscriber would have ACCEPTED it at emit time) so the
// localhost create handler can report it to the CLI. Deliverable never reaches the controller —
// surface ③ writes only Result.
type StartOutcome struct {
	Result      contracts.SessionOpResult
	Deliverable bool
}

// SessionReport is the runtime-local value the localhost report handler builds from the decoded
// started-session report body and passes to Sessions.ReportStarted. It is declared in package
// runtime (NOT package session) because the Sessions interface lives here and session imports
// runtime — so the interface parameter cannot be session.Report without a cycle. The Manager
// translates this into its session-local session.Report for the holder/fold. Source is the hook
// input's `source` (startup, resume, clear or compact): the Manager reads it to tell the claude it
// launched from one started inside that session, and the holder never stores it.
type SessionReport struct {
	Name           string
	SessionId      string
	Cwd            string
	LastActivityAt string
	Source         string
}

// Sessions is the registry-backed session-manager surface: the single reusable seam the
// server, the launch-claude setup step, the monitor, and the SIGTERM handler all reach through
// (so tests inject a fake). Start returns the affected session's identity; an unknown name on a
// name-taking op returns the unknown-session sentinel (session.IsUnknownSession) which the server
// maps to 404; a non-surviving launch returns a plain error the server maps to 500.
//
// List and ListLocal are the two INTERACTIVE halves the cross-kind Drive coordinator merges the
// headless engine's views into — no HTTP surface reaches either directly (both lists are served
// through Drive). The two carry identical views — each enriched off-lock with the derived
// lastActivityAt and title — and differ only in ListLocal's most-recently-active-first order.
// Status is the interactive half of the unified status snapshot the coordinator dispatches to (a
// headless name goes to the engine instead).
type Sessions interface {
	List() contracts.SessionListResponse
	ListLocal() contracts.SessionListResponse
	// Status returns the unified status snapshot for an INTERACTIVE session (name/mode/cwd/
	// lastActivityAt + the interactive-only `attached`); an unknown name returns the unknown-session
	// sentinel (session.IsUnknownSession → 404). The cross-kind Drive coordinator calls it for a name
	// the headless engine does not own.
	Status(name string) (contracts.StatusSnapshot, error)
	// Start creates a fresh session in cwd. It emits ONE open-session signal on success (unless
	// suppressEmit is set, the --attach path) carrying the assigned name, the recorded entry cwd,
	// windowId — the VS Code window the request originated in, empty when there is none (the bot's
	// surface-③ path, or `kc` from a plain pod shell) — and launchId, the extension-launched panel
	// this `kc` is the process of, empty when there is none. It returns the wire result PLUS whether
	// that signal was deliverable (D103). A non-surviving launch returns a plain error (surface ③ /
	// localhost map it to 500) with no emit.
	// initialPrompt is the optional first instruction the created session comes up carrying — handed
	// to the launched process as its first user turn, empty when there is none. It is one-shot: it is
	// never persisted on the session row and no later relaunch replays it.
	Start(cwd, windowId, launchId, initialPrompt string, suppressEmit bool) (StartOutcome, error)
	Stop(name string) error
	// OpenExisting requests the extension open an EXISTING session by name (signal-only — creates no
	// session): it emits one open-session signal carrying the name, the registry's recorded cwd,
	// windowId (the originating VS Code window, empty when there is none) and launchId (the
	// extension-launched panel, empty when there is none) and returns whether the signal was
	// deliverable. An unknown name returns the unknown-session sentinel (session.IsUnknownSession)
	// which the server maps to 404, and emits NO signal.
	OpenExisting(name, windowId, launchId string) (deliverable bool, err error)
	// ReportStarted folds a started-session report (the SessionStart hook's loopback POST) into the
	// registry / report holder under the manager mutex, arrival-order-independently: it stores the
	// report and, if the named registry entry already
	// exists, folds the authoritative sessionId/cwd/lastActivityAt into it immediately. A report for
	// a name with no entry yet is held until the launch/restore step folds it (which on the optimistic
	// create path happens right after the tmux spawn, before survival is known).
	ReportStarted(report SessionReport)
	// QueueResumeNudge records the named session's request to be resumed with a nudge at the next
	// boot, persisting it before returning (the caller asks ahead of a restart it expects to cause).
	// An untracked name returns the unknown-session sentinel (session.IsUnknownSession) and queues
	// nothing — the in-pod MCP tool that calls this turns that into its own refusal.
	QueueResumeNudge(name string) error
	// FoldDisplayFields folds every interactive row's derived display fields — its title derivation
	// and lastActivityAt — onto the registry, writing only where a row's stored values moved, and
	// reports whether it wrote. It is the turn-boundary route's body. A false means nothing was
	// persisted and therefore nothing poked (the sole registry writer pokes on a successful persist,
	// D126), so the caller owes the controller the status-changed signal itself.
	FoldDisplayFields() bool
	RestoreAll() error
	FlipRunningToWasRunning() error
	RunMonitor(ctx context.Context)
}

// StreamEventKind names a response-stream frame (the SSE `event:` field the server frames it as).
type StreamEventKind string

const (
	StreamEventLog        StreamEventKind = "log"
	StreamEventMessage    StreamEventKind = "message"
	StreamEventRaw        StreamEventKind = "raw"
	StreamEventResult     StreamEventKind = "result"
	StreamEventIncomplete StreamEventKind = "incomplete"
)

// StreamEvent is one HTTP-framing response-stream event the SSE response handler renders. It mirrors
// the headless engine's internal Event, but is DELIBERATELY a distinct runtime-level type: the
// headless package imports session, which imports runtime, so runtime cannot import headless to reuse
// its Event without an import cycle. The Drive coordinator translates the engine's Event into this at
// the seam. Kind selects the meaningful payload: Log for a `log` frame, Message for a `message`
// frame, Raw for a `raw` frame, Result for the terminal `result` frame, Status for the bounded-poll
// `incomplete` end marker.
type StreamEvent struct {
	Kind    StreamEventKind
	Log     contracts.LogEvent
	Message contracts.MessageEvent
	Raw     RawFrame
	Result  contracts.ResultEvent
	Status  contracts.HeadlessStatus
}

// RawFrame is a `raw` frame's payload: one line of the session's raw file, which the frame's `data:`
// carries as it is, the raw-file byte offset after it, which its `id:` carries, and the line's tag,
// which a `tag:` field carries on a frame that has one.
type RawFrame struct {
	Line   string
	Offset int
	Tag    string
}

// Drive is the cross-kind session-drive seam both worker front doors (surface ③ and the localhost
// sub-path) reach through — one coordinator over the single headless engine and the tmux manager, so
// there is no second implementation. The headless-only ops (Create/Send/StreamResponse/
// StreamRawResponse/GetLog/Interrupt) forward to the engine; the unified ops (Status/End/List)
// dispatch by which kind owns the name. The concrete impl is drive.Coordinator (wired in main.go);
// the errors returned are the raw engine/manager sentinels the server maps (headless.IsBusy → 409,
// headless/session.IsUnknownSession → 404).
type Drive interface {
	// Create registers a headless session and returns its status snapshot (name assigned, status
	// starting→idle, sessionId the `resume` id when one was given, else empty until the first turn).
	Create(req contracts.HeadlessCreateRequest) (contracts.StatusSnapshot, error)
	// Send delivers one message to a headless session: to an idle or errored one it starts a turn,
	// flipping it busy synchronously, and with midTurn a busy one takes it into its turn in flight
	// while that turn has not decided it is over. ErrBusy for any other send to a session with a turn
	// in flight; the unknown-session sentinel for an unknown/non-headless name.
	Send(name, message string, midTurn bool) error
	// StreamResponse returns the response event stream (log and message events → terminal result, or
	// an incomplete marker at waitMs), replayed from byte offset. The unknown-session sentinel for an
	// unknown/non-headless name (returned BEFORE any frame, so the server writes a 404).
	StreamResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan StreamEvent, error)
	// StreamRawResponse is StreamResponse over the raw file: raw events → terminal result, or an
	// incomplete marker at waitMs, replayed from the raw file's byte offset.
	StreamRawResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan StreamEvent, error)
	// GetLog reads the condensed log head/tail (condensed lines only).
	GetLog(name string, head, tail int) (contracts.SessionLogResponse, error)
	// Interrupt kills a headless session's in-flight turn (no-op-safe on idle).
	Interrupt(name string) error
	// Status returns the unified status snapshot for either kind (headless → engine snapshot with the
	// optional wake-on-idle waitMs; interactive → the manager snapshot with `attached`).
	Status(ctx context.Context, name string, waitMs *int) (contracts.StatusSnapshot, error)
	// End tears down a session, kind-aware (headless teardown or tmux stop). Idempotent for an unknown
	// name either way (204).
	End(name string) error
	// List returns the unified cross-kind list, every entry carrying its `mode`, sorted by name.
	List() contracts.SessionListResponse
	// ListLocal returns the same unified cross-kind list for the localhost sub-path, differing from
	// List only in order: most-recently-active first (the picker renders in list order from this one
	// call) rather than by name.
	ListLocal() contracts.SessionListResponse
}

// Runtime holds the resolved config and the capability handlers, plus the setup state
// (assigned once the step list is known) and the advisory setup-status holder (written by the
// background setup goroutine, read by the server for GET /status).
type Runtime struct {
	Config     *config.Config
	CodeTunnel CodeTunnel
	Sessions   Sessions
	// Drive is the cross-kind session-drive coordinator (slice 075) the surface-③ and localhost muxes
	// reach for the headless ops + the unified status/end/list. It is a PUBLIC field set after
	// construction (like SetupState) — main.go injects the drive.Coordinator over the real engine +
	// manager; the test factory defaults one over its Sessions fake — because it composes the engine +
	// name authority that runtime.New does not receive.
	Drive       Drive
	Notifier    Notifier
	OpenSession OpenSignaler
	Cwds        CwdLister
	// Projects is the env-wide project-command coordinator (slice 076) the surface-③
	// POST /projects/{verb} route reaches. Like Drive it is a PUBLIC field set after construction
	// (main.go injects projects.New over the config's repo dirs; the test factory defaults one),
	// keeping the runtime.New signature stable.
	Projects Projects
	// Viewers is the VS Code viewer-presence claim table (slice 108) the localhost
	// POST /local/viewers route records reports through. A public field like Drive and Projects, set
	// after construction — main.go injects the SAME session.ViewerPresence the reaper reads, the test
	// factory defaults a fake — so runtime.New's signature stays stable.
	Viewers Viewers
	// Sshd is the sshd capability (slice 170) the surface-③ /capabilities/sshd routes and the /status
	// projection read. A PUBLIC field set after construction, like Drive and Projects — main.go
	// injects the concrete *capability.Sshd (whose SetStatusSignal and supervisor the interface
	// deliberately does not expose), so runtime.New's signature stays stable.
	Sshd Sshd
	// Editor is the web editor the /status projection reads. A PUBLIC field set after
	// construction, like Sshd — main.go injects the concrete *capability.Editor, whose SetStatusSignal
	// and supervisor the interface deliberately does not expose.
	Editor Editor
	// Https is the HTTPS of the environment's ports, which the /status projection and the
	// certificate's route read. A PUBLIC field set after construction, like Sshd — main.go injects
	// the concrete *capability.Https, whose SetStatusSignal and listeners the interface deliberately
	// does not expose.
	Https Https
	// StatusSignal is the shared, payload-less status-changed freshness poke (D126) — the same closure
	// main.go injects into every /status producer, held here so the localhost turn-boundary route can
	// fire it for a change no producer of its own owns: Claude itself resolving a turn, which moves
	// the session's derived title and lastActivityAt. A PUBLIC field set after construction, like
	// Drive and Projects; New defaults it to a no-op so a route never calls nil.
	StatusSignal func()
	// EnvUse is the environment's use the /status projection carries. A PUBLIC field set after
	// construction, like Drive and Projects — main.go injects the envuse.Monitor over the SAME viewer
	// presence, sshd and session kinds it samples; the test factory defaults a fake.
	EnvUse      EnvUse
	SetupState  *setupstate.SetupState
	SetupStatus *setupstatus.Holder
}

// New builds a Runtime from its config + capabilities. SetupState is set later by the
// entrypoint once the step list is known; SetupStatus is initialised to an empty holder
// (Snapshot returns nil until the background setup goroutine publishes).
func New(cfg *config.Config, codeTunnel CodeTunnel, sessions Sessions, notifier Notifier, openSession OpenSignaler, cwds CwdLister) *Runtime {
	return &Runtime{
		Config:       cfg,
		CodeTunnel:   codeTunnel,
		Sessions:     sessions,
		Notifier:     notifier,
		OpenSession:  openSession,
		Cwds:         cwds,
		StatusSignal: func() {},
		SetupStatus:  setupstatus.New(),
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

// SetupSnapshot returns a deep copy of the advisory setup status — nil until the background setup
// goroutine has published one — together with whether that status is the sequence's FINAL one. Read
// by the server for GET /status, which serves both halves: the copy as the response's `setup` block
// and the flag as its `setupFinal`.
func (r *Runtime) SetupSnapshot() (*contracts.SetupStatus, bool) {
	if r.SetupStatus == nil {
		return nil, false
	}
	return r.SetupStatus.SnapshotFinal()
}

package session

import (
	"context"
	"errors"
	"log/slog"
	"sort"
	"sync"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/opensession"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
)

// MonitorInterval is the cadence at which the reaper samples tracked tmux sessions for
// liveness. It is the reaper's OWN constant: a reaper that lags a few seconds behind a graceful
// quit is fine, so it is deliberately decoupled from any other cadence in the worker.
const MonitorInterval = 3 * time.Second

// Nudge selects which initial prompt a RESUMED session is launched with: none, the one a session
// interrupted mid-work gets, or the one a session that queued a nudge for a restart it expected gets.
// The launcher (package setup) ships the wording; it lives here because the manager reads the
// interrupted one back out of a transcript (nudgeexclusion.go) and the import direction is
// setup -> session.
type Nudge string

const (
	NudgeNone        Nudge = ""
	NudgeInterrupted Nudge = "interrupted"
	NudgeQueued      Nudge = "queued"
)

// restoreNudge is the initial prompt a RESUMED session receives when the registry says it was still
// working when the pod went down. The wording is settled by operator ruling and ships character for
// character: a model told only that it was interrupted adopts the interruption as its new task, so
// the text both removes the open question that motivates diagnosis and forbids the concrete
// behaviours outright, and points at the transcript rather than at itself. Do not reword it.
const restoreNudge = "Automated platform notice: your environment was restarted mid-task — routine infrastructure, not the operator stopping you, and not caused by your work. The cause is already known and handled; do not investigate the restart or check logs or events. Continue your original task from where the transcript leaves off."

// queuedNudge is the initial prompt a RESUMED session receives when its registry row carries a nudge
// the session queued for itself, ahead of a restart it expected to cause. It ships character for
// character like restoreNudge and says LESS than it: this restart is the one the session asked to be
// woken after, so the text must not tell it the restart was not caused by its work, nor that the
// cause is known and handled. Do not reword it.
const queuedNudge = "Automated platform notice: the environment restart you queued a resume nudge for has happened. Continue your original task from where the transcript leaves off."

// Wording is the prompt each nudge selection ships. NudgeNone carries none; so does any launch that
// is not a resume, which the launcher decides before it asks.
func (n Nudge) Wording() string {
	switch n {
	case NudgeInterrupted:
		return restoreNudge
	case NudgeQueued:
		return queuedNudge
	}
	return ""
}

// launcher is the per-named-session launch primitive the manager drives for start / restore. It is
// an interface so the manager (package session) never imports package setup (which holds the
// concrete *setup.Launcher); that keeps the import direction setup -> session.
type launcher interface {
	// LaunchSession starts or resumes the named session (empty id => fresh) in the resolved
	// absolute cwd (used verbatim as the launch cd target, never WorkRoot-joined), doing the
	// survival-poll + fresh-fallback dance, and returns an error when it does not survive. It BLOCKS
	// through the poll — the boot restore drives it; the create path does not.
	// nudge gives the resumed session a restore prompt as its initial turn; it is honoured on the
	// resume alone (never on a fresh launch, nor on the resume's fresh fallback). fellBack reports
	// that the resume did not survive and the session now running is the fresh fallback.
	LaunchSession(name, sessionID, cwd string, nudge Nudge) (fellBack bool, err error)
	// SpawnSession launches the named session FRESH in the resolved absolute cwd and returns as soon
	// as tmux has spawned it: everything LaunchSession does before the survival poll, none of the
	// waiting. An error means the tmux SPAWN itself failed. It is the create path's optimistic half —
	// the manager persists + emits on its success and hands survival to a background watch.
	// A non-empty initialPrompt is the created session's first user turn, handed to the launched
	// process at spawn; nothing records it, so no later relaunch of that session can carry it.
	SpawnSession(name, cwd, initialPrompt string) error
	// AwaitSurvival blocks the launch-settle window and reports whether the named session is still
	// alive at the end of it (bailing the moment it dies) — SpawnSession's survival half, driven by
	// the manager's background watch, never by a request path.
	AwaitSurvival(name string) bool
	// TmuxAlive reports tmux liveness for the named session via the same seam launches use.
	TmuxAlive(name string) bool
	// TmuxAttached reports whether the named tmux session has a client attached — the daemon-side
	// attach detection the unified interactive status snapshot reports, injected like TmuxAlive.
	TmuxAttached(name string) bool
}

// killSessionFunc kills a named tmux session. The Manager.kill field is typed with it so tests
// replace it with a fake; the production implementation shells out via killTmuxSession.
type killSessionFunc func(name string) error

// noopSignaler is the Manager.openSignaler default before main.go wires the real opensession.Hub
// (via SetOpenSignaler). An emit through it is a harmless no-op (deliverable=false) — which is also
// correct for the boot RestoreAll path (no emit on restore anyway).
type noopSignaler struct{}

func (noopSignaler) Forward(opensession.Signal) {}
func (noopSignaler) Subscribe(string) chan opensession.Signal {
	return make(chan opensession.Signal)
}
func (noopSignaler) Unsubscribe(ch chan opensession.Signal)    {}
func (noopSignaler) DeliverableCount(s opensession.Signal) int { return 0 }
func (noopSignaler) SubscriberCount() int                      { return 0 }
func (noopSignaler) ShutdownC() <-chan struct{}                { return nil }

// Manager is the single reusable seam over the per-env session registry. It owns the registry
// file IO, the running<->was-running status machine, the monitor (reaper), and the SIGTERM
// flip-and-persist routine. Every read-modify-write of the registry is serialized behind one
// mutex (handlers, monitor, SIGTERM handler, and the restore step all mutate it), so the state
// machine is race-free under -race. The worker is the sole on-disk writer of runtime-state.json.
//
// Built so slice 004's MCP reuses these same primitives (Start / Stop).
type Manager struct {
	cfg      *config.Config
	launcher launcher
	// kill terminates a named tmux session (overridable in tests).
	kill killSessionFunc
	// now supplies a freshly-created entry's seeded lastActivityAt so the registry FILE and
	// the live SessionView never carry the 0001-01-01 zero instant; overridable in tests.
	now func() time.Time
	// titler derives each view's display title from the session's transcript — Claude Code's own
	// resume-list algorithm over an mtime+size-cached whole-file read, else the session name
	// (title.go; the result is never empty). It feeds EVERY view path (List, ListLocal, Status):
	// the title travels north on surface ③ exactly as it shows locally, so the field means the
	// same thing on every surface. It is called strictly OFF m.mu (WK-08 — a cold derivation is a
	// whole-file transcript read) and is overridable in tests so they never read a real transcript.
	// Its type is the manager's own widening of the shared seam (managerTitler): the registry fold
	// and the boot seed need the derivation itself — the chain's result plus the stat it was taken
	// at — which no view path does.
	titler managerTitler
	// activity derives lastActivityAt — the instant of the session's last MESSAGE — from the message
	// RECORDS in the transcript (never the file's mtime, which tracks Claude's own untimestamped
	// bookkeeping writes too; D164, see lastactivity.go). It falls back to the row's stored timestamp
	// when no last-message instant is resolvable: no transcript, or a read window holding no
	// timestamped record. Like the titler it feeds EVERY view path (List, ListLocal, Status) — the
	// field means the same thing on all of them — is called strictly OFF m.mu (WK-08), and is
	// overridable in tests so they never read a real transcript.
	activity lastActivityDeriver
	// openSignaler is the open-session hub the manager Forwards a signal to on a genuine create
	// (Start) and on an open-existing request (OpenExisting), and reads DeliverableCount from for
	// deliverability (D103). It is field-injected (the kill/now/titler idiom): NewManager
	// defaults it to a no-op so the signature stays stable; production wires the real
	// opensession.Hub via SetOpenSignaler; in-package tests set it directly (like m.kill).
	openSignaler runtime.OpenSignaler
	// statusSignal is the worker-status freshness poke (status-changed) fired from inside write() — the
	// session half of the whole-/status signal (D126). Coupling it to the sole registry writer means
	// every mutation (create / stop / late fold / reap / restore / SIGTERM flip) pokes the
	// controller without a separate call at each op; it fires ONLY on a successful persist, so a failed
	// write never signals state that did not land (WK-08). It is field-injected (the openSignaler
	// idiom): NewManager defaults it to a no-op so the signature stays stable; production wires the
	// shared closure via SetStatusSignal; in-package tests set it directly. Firing under m.mu is safe
	// (hub.Forward takes only the hub's own lock and never re-enters the manager).
	statusSignal func()
	// holder is the standalone in-memory started-session report holder (replacing the on-disk
	// marker). It is constructed ONCE in main.go and threaded in as a shared reference, not a
	// privately-allocated field. Every holder read-modify-write on the manager's side runs under
	// m.mu.
	holder *ReportHolder
	// authority is the single cross-kind name allocator (slice 075). The tmux Start path reserves its
	// name over the UNION of the durable tmux rows and the live headless set through it (never a bare
	// LowestFreeName that ignores the headless kind), so a tmux start and a headless create can never
	// collide. NewManager defaults it to a private NewNameAuthority (in-package tests use that);
	// main.go injects the SAME instance the headless engine holds via SetNameAuthority so the two
	// kinds share one lock.
	authority *NameAuthority
	// dispatchWatch runs the create path's post-launch survival watch. PRODUCTION default (set in
	// NewManager): a goroutine — Start returns the moment tmux has spawned Claude and the watch waits
	// out the settle window off the request path. The in-package tests set it in their newManager
	// helper to run the watch SYNCHRONOUSLY (and a death-path test holds the closure and runs it by
	// hand), so the whole suite is deterministic: no sleeps, no tickers, no goroutine outliving a test.
	// It is field-injected (the kill/now/openSignaler idiom) so NewManager's signature stays stable.
	//
	// Whatever it does, it is ALWAYS invoked from OUTSIDE the manager mutex: the watch's death path
	// reaps through reapDead, whose contract is "caller must NOT hold the lock" — dispatching from
	// inside Start's critical section would deadlock the synchronous form.
	dispatchWatch func(watch func())

	// restoreGate is closed EXACTLY once — when RestoreAll returns nil — to release RunMonitor's
	// reaping (WK-07). The registry is persistent across pod recreation, so reaping before restore
	// could delete not-yet-restored entries and lose them; gating strictly on RestoreAll SUCCESS
	// prevents that. gateOnce makes the close idempotent. Both are internal to this single *Manager
	// (opened by RestoreAll, consumed by RunMonitor), so NewManager's signature stays stable.
	restoreGate chan struct{}
	gateOnce    sync.Once

	// shuttingDown is raised by FlipRunningToWasRunning and never lowered: it marks the SIGTERM
	// transaction as having run, which is what makes the flip the LAST registry mutation of the
	// pod's lifetime — the boot restore reads it under m.mu at every one of its own write points and
	// stops there. It is the only stop signal available: RunSetup, hence RestoreAll, runs in a
	// context-free goroutine that outlives drain and graceful shutdown (cmd/worker/main.go), so
	// there is no context to cancel. Guarded by mu.
	shuttingDown bool

	mu sync.Mutex
}

// NewManager builds a Manager wired to the launch primitive, the shared report holder, and the
// production seams. The open-session signaler defaults to a no-op (field-injection keeps the
// signature stable); main.go wires the real opensession.Hub via SetOpenSignaler.
func NewManager(cfg *config.Config, l launcher, holder *ReportHolder) *Manager {
	return &Manager{
		cfg:           cfg,
		launcher:      l,
		kill:          killTmuxSession,
		now:           time.Now,
		titler:        NewTranscriptTitler(cfg),
		activity:      newTranscriptActivity(cfg),
		openSignaler:  noopSignaler{},
		statusSignal:  func() {},
		holder:        holder,
		authority:     NewNameAuthority(),
		dispatchWatch: func(watch func()) { go watch() },
		restoreGate:   make(chan struct{}),
	}
}

// SetNameAuthority wires the shared cross-kind name authority (called once from main.go after
// NewManager, so the tmux Start path and the headless engine allocate over the SAME union under one
// lock). NewManager's signature stays stable; in-package tests set m.authority directly.
func (m *Manager) SetNameAuthority(a *NameAuthority) {
	m.authority = a
}

// SetOpenSignaler wires the real open-session hub (called once from main.go after NewManager).
// NewManager's signature stays stable; this is the production-only setter (in-package tests set the
// field directly).
func (m *Manager) SetOpenSignaler(s runtime.OpenSignaler) {
	m.openSignaler = s
}

// SetStatusSignal wires the shared status-changed freshness closure (called once from main.go after
// NewManager). NewManager's signature stays stable; this is the production-only setter (in-package
// tests set the field directly, like m.openSignaler).
func (m *Manager) SetStatusSignal(s func()) {
	m.statusSignal = s
}

// --- registry IO under the lock ---

func (m *Manager) read() contracts.RuntimeState {
	return ReadRegistry()
}

// write persists the registry and, on a successful persist ONLY, fires the freshness poke. Because
// it is the SINGLE funnel every registry mutation passes through, it is also the single place a
// failed persist is LOGGED: one slog.Error carrying the registry PATH and the error (plus the
// caller's key/value context pairs — the create path from the outage emits "op", "launch", "name",
// "claude"), after which the error is returned unchanged. Logging here rather than at each call
// site is what makes "every registry-write failure is logged exactly once" hold for EVERY caller —
// including callers that do not exist yet — so no caller of write adds an error log OF THE WRITE
// FAILURE itself (#198: the state-dir EACCES that made the prd session-create 500 undiagnosable).
// An enclosing layer may still record its own, differently-framed failure — on the restore path
// setupstate.RunSetup logs the failing setup step ("setup step failed", "step", "launch-claude") —
// which is the step's record, not a second log of the registry write, and must stay.
func (m *Manager) write(state contracts.RuntimeState, logCtx ...any) error {
	if err := WriteRegistry(state); err != nil {
		slog.Error("failed to persist session registry", append([]any{"path", RegistryPath(), "error", err}, logCtx...)...)
		return err
	}
	// Fire the freshness poke ONLY after a successful persist, under m.mu (the caller holds it), so a
	// re-reading controller always observes the just-written registry and a failed write never signals
	// state that did not land (WK-08). Every registry mutation funnels through this one writer.
	m.statusSignal()
	return nil
}

// findIndex returns the index of the named entry, or -1.
func findIndex(state contracts.RuntimeState, name string) int {
	for i := range state.Sessions {
		if state.Sessions[i].Name == name {
			return i
		}
	}
	return -1
}

// freshEntry builds a new running entry seeded with the original resolved cwd from resolveCwd
// (the canonical record, D081) + the wall-clock now. For an existing dir this equals the launch
// target; a launch-time existence fallback (D091) never changes what is recorded here.
func (m *Manager) freshEntry(name, cwd string) contracts.SessionEntry {
	return contracts.SessionEntry{
		Name:           name,
		SessionId:      "",
		Cwd:            cwd,
		LastActivityAt: m.now().UTC(),
		Status:         contracts.SessionRegistryStatusRunning,
	}
}

// resolveCwd is the SINGLE cwd-resolution point (D081, refined by D091): an empty requested cwd
// defaults to the env's configured launch cwd (cfg.LaunchCwd() — the relative env.cwd default joined
// onto WorkRoot once); a non-empty requested cwd is normalized through the ONE shared rule
// (config.ResolveLaunchCwd) — an absolute cwd is returned VERBATIM (so /home/me is not re-rooted to
// /work/home/me), while a relative/stale recorded cwd is WorkRoot-joined once instead of being
// cd-ed raw from the worker's process cwd (/) (#79/#81/WK-03/WK-07). The one resolved string feeds
// BOTH the seed (freshEntry) AND the launch target (LaunchSession), so
// seed-form == match-form == launch-target (RE-03).
func (m *Manager) resolveCwd(requested string) string {
	if requested == "" {
		return m.cfg.LaunchCwd()
	}
	return config.ResolveLaunchCwd(m.cfg.WorkRoot, requested)
}

// --- start / stop primitives ---

// Start auto-assigns the lowest-free name, launches a fresh Claude in the resolved cwd (an empty
// cwd defaults to the env's configured launch cwd, so the surface-③ / bot path is unchanged; a
// non-empty cwd is the TUI's absolute pwd used verbatim), persists the entry (status running), emits
// the open-session signal and RETURNS — all as soon as tmux has SPAWNED Claude. The create path is
// OPTIMISTIC: it does not block on the ~3 s launch-settle survival poll (that was ~3 s of the ~4 s
// create latency); survival is decided afterwards by a background watch (watchLaunch), which logs a
// death and reaps the row it optimistically persisted. The boot restore keeps the BLOCKING poll —
// only create is optimistic.
//
// The one create failure that survives is a failing tmux SPAWN (or a failing registry write): it
// returns an error (surface-③ maps it to 500) with no entry persisted AND no open-session signal
// (WK-04). A Claude that spawns and then dies instantly now returns SUCCESS — the accepted
// consequence — and the watch removes the row.
//
// On success it emits ONE open-session signal (WK-03) carrying the assigned name, the RECORDED
// entry cwd (what the persist step wrote, after any FoldReport overwrite — NOT a recomputed
// resolveCwd(cwd), so the emitted cwd can never diverge from the registry cwd a later open-existing
// carries, WK-02), windowId and launchId, and reports whether it was deliverable (a connected
// subscriber would have ACCEPTED it at emit time). windowId is the VS Code window the request
// originated in and launchId the extension-launched panel it ran in, both empty when there is none —
// they describe the REQUEST and are never persisted onto the session row.
// suppressEmit (the --attach path) skips the Forward and leaves deliverable=false. The emit runs
// under the manager lock; Forward is non-blocking so it cannot stall the lock. The row is persisted
// BEFORE the SessionStart hook has reported, so the result's sessionId is typically empty; it
// converges when ReportStarted folds the real id into the existing row (PATH 1b).
//
// initialPrompt is the create's optional first instruction: it reaches the launched process as its
// first user turn and is never persisted on the row, so a resume, a boot restore or any other later
// relaunch of the session carries none.
func (m *Manager) Start(cwd, windowId, launchId, initialPrompt string, suppressEmit bool) (runtime.StartOutcome, error) {
	out, name, err := m.startLocked(cwd, windowId, launchId, initialPrompt, suppressEmit)
	if err != nil {
		return runtime.StartOutcome{}, err
	}
	// Dispatch the survival watch OUTSIDE the critical section startLocked just left: its death path
	// goes through reapDead, which takes m.mu itself ("caller must NOT hold the lock"). Dispatching
	// from inside would deadlock the synchronous form the tests inject.
	m.dispatchWatch(func() { m.watchLaunch(name) })
	return out, nil
}

// startLocked is Start's critical section: allocate the name, spawn, persist, emit. It returns the
// allocated name alongside the outcome so Start can dispatch the survival watch for it once the lock
// is released. Everything it does is unchanged from the blocking era EXCEPT that the persist no longer
// waits for survival.
func (m *Manager) startLocked(cwd, windowId, launchId, initialPrompt string, suppressEmit bool) (runtime.StartOutcome, string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()

	// Reserve the name over the cross-kind union (durable tmux rows ∪ live headless set) so it never
	// collides with a live headless session. The reservation is released once spawnAndRecord has
	// persisted the row (the durable read then covers it) OR the spawn failed (no row persisted, so
	// the phantom reservation must be dropped) — either way the deferred Release is correct, and it
	// runs before m.mu.Unlock (LIFO), inside the same critical section that persisted the row.
	name := m.authority.Allocate(contracts.SessionModeInteractive)
	defer m.authority.Release(name)
	result, recordedCwd, err := m.spawnAndRecord(name, m.resolveCwd(cwd), initialPrompt)
	if err != nil {
		return runtime.StartOutcome{}, "", err // NO emit, no row (WK-04)
	}
	deliverable := false
	if !suppressEmit {
		deliverable = m.emitOpenSignal(result.Name, recordedCwd, windowId, launchId)
	}
	return runtime.StartOutcome{Result: result, Deliverable: deliverable}, name, nil
}

// watchLaunch is the background half of the optimistic create path: it waits out the launch-settle
// window on the launcher's survival poll and, when the freshly spawned Claude did NOT survive, reaps
// the row Start optimistically persisted and logs the death loudly — so a session that collapsed on
// launch disappears from the list immediately rather than up to a MonitorInterval later.
//
// It runs OFF the manager mutex (Start dispatches it after unlocking) and touches the registry only
// through reapDead, which locks internally and whose in-lock re-checks are the safety guard: a
// was-running row (the SIGTERM flip landed in the gap) is never reaped, nor is a name that went
// re-alive (a restore relaunch). The monitor stays the backstop, unchanged.
//
// The poll bails the moment tmux reports the session gone, which is EXACTLY what a deliberate Stop
// inside the settle window also looks like — the launcher cannot tell them apart. So the reap, not
// the poll, decides whether this was a death: reapDead removes the row only if it is still the
// running row we launched and it is still dead, and the ERROR line is keyed off that removal. A stop
// (row already gone), a restore relaunch (re-alive) and a SIGTERM flip (was-running) therefore reap
// nothing and log nothing — the console must not carry a "died" ERROR for a deliberate teardown.
func (m *Manager) watchLaunch(name string) {
	if m.launcher.AwaitSurvival(name) {
		return // survived — the optimistic row was right; nothing to do
	}
	reaped, err := m.reapDead(name)
	if err != nil {
		// The only failure mode is a failed registry persist, which the sole writer (m.write) has
		// already logged with the reap framing; logging it here would be a second line for one event.
		// There is no caller to return it to, and the monitor retries the reap on its next tick.
		return
	}
	if reaped {
		slog.Error("session died right after launch; removed it from the registry", "name", name)
	}
}

// OpenExisting requests the extension open an EXISTING session by name (signal-only — it creates no
// session). It looks the name up under the manager lock, returns ErrUnknownSession (mapped to 404)
// with NO emit for an unknown name — with or without a window id, the name error is decided before
// the body's contribution is used — else emits ONE open-session signal carrying the name, the
// registry's recorded cwd (so a cross-folder reconnect opens in the session's own dir, WK-14),
// windowId and launchId, and reports deliverability (WK-06/07). This is the SAME signal shape Start
// emits: the extension cannot tell the two emitters apart and does not need to.
func (m *Manager) OpenExisting(name, windowId, launchId string) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()

	state := m.read()
	idx := findIndex(state, name)
	if idx < 0 {
		return false, ErrUnknownSession // NO emit (WK-06)
	}
	return m.emitOpenSignal(name, state.Sessions[idx].Cwd, windowId, launchId), nil
}

// ReportStarted folds a started-session report (the SessionStart hook's loopback POST) into the
// registry / report holder arrival-order-independently (PATH 1b). Under the manager mutex it: (a)
// translates the runtime-local report into the session-local Report and stores it in the holder;
// (b) if the named registry entry ALREADY exists, folds the authoritative
// sessionId/cwd/lastActivityAt into it and persists. A report for a
// name with no entry yet (no launch in flight) is left in the holder for the launch-time fold (PATH
// 2c) of record/restoreOne. A report that arrives DURING a locked launch is blocked here on m.mu until
// the launch releases it, so the launch's PATH-2c fold sees an empty holder and convergence happens
// through this method once the entry exists. On the OPTIMISTIC create path this 1b fold is the normal
// way a row gets its id: Start persists the row before the hook can report, so the id lands here.
//
// A report from a claude started INSIDE the session folds nothing and is not held (nestedStart).
func (m *Manager) ReportStarted(report runtime.SessionReport) {
	m.mu.Lock()
	defer m.mu.Unlock()

	state := m.read()
	idx := findIndex(state, report.Name)
	if idx >= 0 && nestedStart(state.Sessions[idx], report) {
		slog.Warn("ignored the start of a claude nested in a session", "name", report.Name,
			"sessionId", state.Sessions[idx].SessionId, "nestedSessionId", report.SessionId, "nestedCwd", report.Cwd)
		return
	}

	r := Report{
		SessionId:      report.SessionId,
		Cwd:            report.Cwd,
		LastActivityAt: report.LastActivityAt,
	}
	m.holder.Put(report.Name, r)

	if idx < 0 {
		return // no entry yet; the launch/restore step folds it when it records the row
	}
	FoldReport(&state.Sessions[idx], r)
	entry := state.Sessions[idx]
	// The sole writer logs a failed persist (path + error + this context); the fold is simply dropped
	// (the holder keeps the report, so a later write converges).
	if err := m.write(state, "op", "fold-report", "name", report.Name); err != nil {
		return
	}
	slog.Info("folded session report", "name", report.Name, "sessionId", entry.SessionId)
}

// reportSourceStartup is the SessionStart hook input's `source` for a claude process starting up, as
// opposed to resuming, clearing or compacting a conversation inside a process already running.
const reportSourceStartup = "startup"

// nestedStart reports whether a started-session report comes from a claude started inside the
// session — a `claude -p` from a Bash tool call, a TUI in a tmux of its own — rather than from the one
// the worker launched. Every descendant of the session inherits $KUBECODER_SESSION_NAME, so the name
// alone cannot tell them apart. The process the worker launched reports `startup` only as its first
// report, against a row that holds no id yet: a fresh launch seeds the row without one, and the resume
// fallback blanks the stale one (restoreOne). A `startup` against a row that already holds a different
// id is therefore someone else's.
//
// Only a fresh start is caught. A nested `claude --resume`/`--continue`, or `/clear` in a nested TUI,
// reports `resume` or `clear` — the same as the session's own `/resume` and `/clear`, which must fold —
// and still re-points the row.
func nestedStart(entry contracts.SessionEntry, report runtime.SessionReport) bool {
	return report.Source == reportSourceStartup && entry.SessionId != "" && report.SessionId != entry.SessionId
}

// emitOpenSignal builds the one Signal both emitters send, reads how many connected subscribers
// would ACCEPT it (deliverability at emit time — a single non-blocking read, still non-atomic with
// the fan-out, the accepted caveat D103) then Forwards it. Deliverability is routing-aware: a
// windowId no live subscriber declared counts zero, so `kc` falls back to attaching in place rather
// than confirming an open no window will perform. The launch id rides along without touching that
// read: routing is the window id's alone. Caller holds the lock; Forward is non-blocking.
func (m *Manager) emitOpenSignal(name, cwd, windowId, launchId string) bool {
	sig := opensession.Signal{Name: name, Cwd: cwd, WindowId: windowId, LaunchId: launchId}
	deliverable := m.openSignaler.DeliverableCount(sig) > 0
	m.openSignaler.Forward(sig)
	slog.Info("open-session signal emitted", "name", name, "cwd", cwd, "windowId", windowId, "launchId", launchId, "deliverable", deliverable)
	return deliverable
}

// Stop kills the named tmux session and removes its registry entry. It is idempotent: an
// unknown / already-stopped name is a no-op (kill of an absent session and remove of an absent
// entry both succeed), so the surface-③ DELETE always returns 204.
func (m *Manager) Stop(name string) error {
	m.mu.Lock()
	defer m.mu.Unlock()

	if err := m.kill(name); err != nil {
		return err
	}
	state := m.read()
	idx := findIndex(state, name)
	if idx < 0 {
		return nil // already gone — idempotent
	}
	state.Sessions = append(state.Sessions[:idx], state.Sessions[idx+1:]...)
	if err := m.write(state, "op", "stop", "name", name); err != nil {
		return err
	}
	m.holder.Clear(name)
	slog.Info("session stopped", "name", name)
	return nil
}

// spawnAndRecord is the create path's launch step: clear the holder, SPAWN the session fresh (no
// survival wait — the background watch decides that), then persist + fold. A failing spawn persists
// nothing. The initialPrompt is handed to the spawn and goes no further: the record step below writes
// the row without it. Caller must hold the mutex.
func (m *Manager) spawnAndRecord(name, cwd, initialPrompt string) (contracts.SessionOpResult, string, error) {
	m.holder.Clear(name)
	if err := m.launcher.SpawnSession(name, cwd, initialPrompt); err != nil {
		return contracts.SessionOpResult{}, "", err
	}
	return m.record(name, cwd)
}

// record persists the running entry for a just-launched session (seeded with the launch cwd), folds
// any waiting hook report from the holder, and returns the op result PLUS the RECORDED entry cwd (the
// seeded cwd after any FoldReport overwrite) so Start can emit the open-session signal carrying the
// exact cwd the registry holds. It NEVER emits a signal itself — the emit lives in Start (WK-04).
//
// The holder is cleared before every fresh launch (spawnAndRecord above) because a reused name may
// still carry a PRIOR session's report: the fold then reads either the NEW hook's report or nothing (a
// defined empty id) — never the stale prior id. The lock is held continuously from the holder clear
// through this fold, so no ReportStarted for the prior session can interleave to re-seed the holder.
// On the create path the row is now persisted BEFORE the hook has had time to report, so the fold
// usually finds an empty holder and the id arrives later via ReportStarted (PATH 1b) — the normal
// case, not the rare one. Caller must hold the mutex.
func (m *Manager) record(name, cwd string) (contracts.SessionOpResult, string, error) {
	state := m.read()
	idx := findIndex(state, name)
	if idx < 0 {
		state.Sessions = append(state.Sessions, m.freshEntry(name, cwd))
		idx = len(state.Sessions) - 1
	} else {
		state.Sessions[idx] = m.freshEntry(name, cwd)
	}
	if report, ok := m.holder.Read(name); ok {
		FoldReport(&state.Sessions[idx], report)
	}
	entry := state.Sessions[idx]
	if err := m.write(state, "op", "launch", "name", name); err != nil {
		return contracts.SessionOpResult{}, "", err
	}

	slog.Info("session started", "name", name, "sessionId", entry.SessionId, "cwd", entry.Cwd)
	return contracts.SessionOpResult{
		Name:      entry.Name,
		SessionId: entry.SessionId,
		State:     contracts.SessionStateRunning,
	}, entry.Cwd, nil
}

// --- queued resume nudge ---

// QueueResumeNudge records the named session's own request to be nudged at the next boot, and
// persists it BEFORE returning: the caller asks ahead of a restart it expects to trigger itself, so
// the request is only worth anything once it is on disk.
//
// It refuses an untracked name with the unknown-session sentinel rather than appending a row: the
// only rows the boot restore resumes are the tmux sessions the registry already tracks, so a row
// invented here would be a session nothing ever launched. A name that is already queued is
// accepted again and stays queued (the request has no count).
func (m *Manager) QueueResumeNudge(name string) error {
	m.mu.Lock()
	defer m.mu.Unlock()

	state := m.read()
	idx := findIndex(state, name)
	if idx < 0 {
		return ErrUnknownSession
	}
	queued := true
	state.Sessions[idx].NudgeQueued = &queued
	if err := m.write(state, "op", "queue-nudge", "name", name); err != nil {
		return err
	}
	slog.Info("resume nudge queued for the next boot", "name", name)
	return nil
}

// --- restore-on-boot ---

// RestoreAll restores every tracked session sequentially (staggered), forcing status running,
// and is the body of the launch-claude setup step. An empty registry seeds nothing and the step
// still completes (the env stays Ready with no sessions). A session already alive in tmux is
// left as-is; a dead/un-resumable id falls back to fresh KEEPING the slot. Only a genuinely
// failing fresh launch raises (which fails setup -> /readyz not ready, the correct loud failure).
// A SIGTERM landing mid-restore is not a failure either: the loop abandons the remaining rows and
// returns nil, so a pod shutting down on its way up never emits a spurious bring-up error.
//
// On SUCCESS (a nil return) it opens the reaper gate, releasing RunMonitor's first reaping tick
// (WK-07). A failing restore does NOT open the gate — the persistent registry may still hold
// not-yet-restored entries the reaper must not delete; the pod is not-Ready and being recreated, so
// an idle reaper is acceptable. A shutdown-abandoned restore opens it and is safe to: every row it
// left behind is was-running, which reapDead refuses to reap on any path.
func (m *Manager) RestoreAll() error {
	if err := m.restoreAll(); err != nil {
		return err
	}
	m.openReaperGate()
	return nil
}

// openReaperGate closes the restore gate exactly once, releasing RunMonitor's reaping loop.
func (m *Manager) openReaperGate() {
	m.gateOnce.Do(func() { close(m.restoreGate) })
}

// restoreAll is RestoreAll's body; RestoreAll gates the reaper on its nil return (so the gate opens
// strictly on restore SUCCESS, never mid-restore).
//
// It takes m.mu ONE ROW AT A TIME rather than across the whole loop, so a Manager.List caller waits
// on the launches around it rather than on the session count: the row holding the lock, plus at most
// one more, because Go's mutex lets the loop's next iteration barge past a waiter that has not yet
// lost a round and hands the lock off directly only on the round after — which is why
// TestListAnswersWhileTheRestoreIsStillRunning asserts the list answers before the LAST row rather
// than after the first. Two resume-fallback rows at ~6 s each is the worst case, still inside the
// controller's 15 s worker read timeout; a hold across the whole loop blows that budget at roughly
// six rows, and a timed-out pull is indistinguishable to the controller from an unreachable worker.
//
// Nothing depends on the restore being atomic: the reaper gate is opened by RestoreAll on its nil
// return rather than by the lock, the name authority allocates over the durable registry file (whose
// rows are all present throughout), and restoreOne's skip-if-alive plus reapDead's in-lock re-checks
// were built for interleaving. A /status landing mid-restore reports a not-yet-restored row as
// stopped, derived from tmux liveness like every other row, and each restored row's write pokes the
// controller to re-read.
//
// What the per-row lock gives up in atomicity it takes back through the shutdown mark: every one of
// the loop's own acquisitions re-reads it, so the SIGTERM flip is the last registry mutation of the
// pod's lifetime even though it can land between two rows.
func (m *Manager) restoreAll() error {
	names, nudges, err := m.beginRestore()
	if err != nil {
		return err
	}
	for _, name := range names {
		carryOn, err := m.restoreRow(name, nudges[name])
		if err != nil {
			return err
		}
		if !carryOn {
			return nil
		}
	}
	return nil
}

// beginRestore opens the restore under ONE acquisition of m.mu: it captures every row's
// restore-nudge verdict by name (which must happen before the first relaunch, see
// captureRestoreNudges), persists the crash-path half of that capture, and returns the names to
// restore in registry order. An empty registry returns no names and launches nothing. Caller must
// NOT hold the mutex.
//
// It is also the first of the restore's two shutdown-mark checks. Taking the mark and the persist
// under the same lock is what makes both interleavings safe: a flip that lands FIRST finds the
// registry untouched and leaves the restore doing nothing at all, and a flip that lands SECOND
// finds every crash-path row already was-running and so skips it, which is what preserves the
// verdict captured here.
func (m *Manager) beginRestore() ([]string, map[string]claudeVerdict, error) {
	m.mu.Lock()
	defer m.mu.Unlock()

	if m.shuttingDown {
		slog.Info("pod is shutting down; restoring nothing", "mode", "shutdown-flipped")
		return nil, nil, nil
	}

	state := m.read()
	if len(state.Sessions) == 0 {
		slog.Info("empty registry; restoring nothing", "mode", "empty-registry")
		return nil, nil, nil
	}

	slog.Info("restoring sessions", "count", len(state.Sessions))
	names := make([]string, 0, len(state.Sessions))
	for _, s := range state.Sessions {
		names = append(names, s.Name)
	}
	nudges := m.captureRestoreNudges(state)
	if err := m.persistCapture(state, nudges); err != nil {
		return nil, nil, err
	}
	return names, nudges, nil
}

// persistCapture makes the crash-path half of the boot capture DURABLE, before the first relaunch:
// every row still persisted running (the crash path — no flip ran) reaches disk as was-running
// carrying the verdict just inferred for it, which is what a was-running row means on any other
// path too. Rows already was-running are left exactly as the previous shutdown's flip wrote them.
// Writes nothing when no row is on the crash path.
//
// Two things rest on it. A SIGTERM that cuts the restore loop short leaves every unreached row
// holding the verdict this boot established rather than the running / no-evidence shape the crashed
// pod left. And the flip that fires afterwards only ever re-infers rows THIS boot relaunched, whose
// `claude` is alive and whose status file is current: the flip touches running rows alone, so with
// the crash-path rows already was-running it can no longer re-infer one over a status directory the
// boot's own first relaunch already swept — which would resolve to not-working and overwrite the
// correct answer with a false the next boot would read back as "do not nudge".
//
// The state it mutates is not threaded onward: every row is re-read fresh under its own lock in
// restoreRow. Caller must hold the mutex.
func (m *Manager) persistCapture(state contracts.RuntimeState, nudges map[string]claudeVerdict) error {
	captured := 0
	for i := range state.Sessions {
		if state.Sessions[i].Status != contracts.SessionRegistryStatusRunning {
			continue
		}
		state.Sessions[i].Status = contracts.SessionRegistryStatusWasRunning
		recordEvidence(&state.Sessions[i], nudges[state.Sessions[i].Name])
		captured++
	}
	if captured == 0 {
		return nil
	}
	slog.Info("persisted the boot capture for crash-path rows", "count", captured)
	return m.write(state, "op", "restore-capture")
}

// restoreRow restores the named row under its OWN acquisition of m.mu, re-reading the registry
// INSIDE that lock so every iteration is a whole read-modify-write cycle (registry-and-tmux.md): an
// operation that landed in the gap between two iterations is carried forward instead of being
// clobbered by a snapshot read before it, and a row a mid-boot Stop removed is skipped instead of
// being resurrected. evidence is the verdict captured before the first relaunch, handed over by name.
// The transcript facts the row's nudge exclusion rests on are read first, off the lock (WK-08).
// Caller must NOT hold the mutex.
//
// It reports whether the restore may CARRY ON. A false means the SIGTERM flip has landed: this row
// and every row behind it are left untouched and unlaunched — the pod is exiting — each keeping the
// status and verdict the flip or beginRestore's capture gave it.
func (m *Manager) restoreRow(name string, evidence claudeVerdict) (bool, error) {
	facts := m.readExclusionFacts(name, evidence)

	m.mu.Lock()
	defer m.mu.Unlock()

	if m.shuttingDown {
		slog.Info("pod is shutting down; abandoning the restore", "name", name)
		return false, nil
	}

	state := m.read()
	idx := findIndex(state, name)
	if idx < 0 {
		slog.Info("session no longer tracked; skipping restore", "name", name)
		return true, nil
	}
	_, err := m.restoreOne(&state, state.Sessions[idx], evidence, facts)
	return true, err
}

// captureRestoreNudges records every row's restore-nudge verdict BY NAME, from the two capture
// points: a row still persisted RUNNING is the crash path — SIGKILL / OOM / node loss, where no
// SIGTERM flip ran — so its verdict is inferred here from Claude Code's own status file, while a
// was-running row already carries the flip's authoritative verdict (taken while `claude` was alive
// and its file current) and is read back rather than re-inferred.
//
// It must run BEFORE the first session is relaunched: status files are named by pid and a new pod
// reuses the previous pod's pid numbers, so a relaunched `claude` can overwrite the evidence of a row
// behind it in the loop. That is why it takes one snapshot here rather than reading per row. The verdicts travel by
// NAME rather than stamped on a snapshot the loop threads through, because each row is re-read fresh
// under its own lock — a stamped snapshot would be exactly the stale write that re-read exists to
// avoid. Caller must hold the mutex.
func (m *Manager) captureRestoreNudges(state contracts.RuntimeState) map[string]claudeVerdict {
	activity := readClaudeActivity(m.cfg.Home)
	nudges := make(map[string]claudeVerdict, len(state.Sessions))
	for _, s := range state.Sessions {
		if s.Status == contracts.SessionRegistryStatusRunning {
			nudges[s.Name] = activity.evidence(s.Name, s.SessionId)
			continue
		}
		nudges[s.Name] = recordedEvidence(s)
	}
	return nudges
}

// recordEvidence stamps a capture point's verdict on a row: wasWorking, and for a working session
// wasWorkingShell, whether its turn had finished with a background shell still running.
func recordEvidence(e *contracts.SessionEntry, v claudeVerdict) {
	working := v.working
	e.WasWorking = &working
	e.WasWorkingShell = nil
	if working {
		shell := !v.midTurn
		e.WasWorkingShell = &shell
	}
}

// recordedEvidence reads back the verdict a capture point stamped on a row. A working verdict with no
// wasWorkingShell reads as a turn in flight: a worker from before the qualifier recorded it, and it
// cannot tell the two apart.
func recordedEvidence(e contracts.SessionEntry) claudeVerdict {
	working := e.WasWorking != nil && *e.WasWorking
	shell := working && e.WasWorkingShell != nil && *e.WasWorkingShell
	return claudeVerdict{working: working, midTurn: working && !shell}
}

// chooseNudge picks the prompt this restore resumes the row with. A queued nudge OUTRANKS the
// was-working evidence: a session that asked for one ahead of its own rollout has the better
// account of why the pod went down, and the interrupted wording denies that account outright.
//
// The two inputs reach it differently. wasWorking is the verdict captured BEFORE the first relaunch
// and handed over by name — any launch can overwrite the status file it was inferred from, so it
// must never be re-read here. The queued flag is durable registry state, read straight off the
// freshly re-read row.
func chooseNudge(entry contracts.SessionEntry, wasWorking bool) Nudge {
	if entry.SessionId == "" {
		return NudgeNone
	}
	if entry.NudgeQueued != nil && *entry.NudgeQueued {
		return NudgeQueued
	}
	if wasWorking {
		return NudgeInterrupted
	}
	return NudgeNone
}

// restoreOne restores a single entry into state (skip-if-alive, resume->fresh-fallback keeping
// the slot, force running, fold any waiting hook report), persisting after each so a crash
// mid-restore leaves a consistent file. Caller must hold the mutex.
//
// It is also where both nudge inputs are CONSUMED: the was-working evidence and the row's own queued
// request each resume the session with a prompt (chooseNudge), and the row this restore persists
// carries neither afterwards. Nothing records that a nudge was delivered — the next shutdown or boot
// recomputes the evidence from scratch, so a session cut off a second time is nudged again, while a
// queued request fires once and is gone. The clear is owed on every path, the skip-if-alive one
// (which launches nothing) included.
//
// And it is where the row's nudge exclusion is decided (nudgeexclusion.go): ended once facts show a
// turn of the session's own since it was set, then carried, dropped or started by the nudge this
// restore launches with.
func (m *Manager) restoreOne(state *contracts.RuntimeState, entry contracts.SessionEntry, evidence claudeVerdict, facts exclusionFacts) (contracts.SessionEntry, error) {
	name := entry.Name
	nudge := chooseNudge(entry, evidence.working)
	entry.WasWorking = nil
	entry.WasWorkingShell = nil
	entry.NudgeQueued = nil
	facts = facts.of(entry)
	if facts.ownTurn {
		entry.NudgeExclusion = nil
	}

	if m.launcher.TmuxAlive(name) {
		slog.Info("session already alive; skipping restore", "name", name)
		entry.Status = contracts.SessionRegistryStatusRunning
		return m.upsert(state, entry)
	}

	mode := "fresh"
	if entry.SessionId != "" {
		mode = "resume"
	}
	entry.NudgeExclusion = exclusionAfter(entry.NudgeExclusion, nudge, evidence, facts)
	slog.Info("restoring session", "name", name, "mode", mode, "cwd", entry.Cwd, "nudge", nudge,
		"nudgeExcluded", entry.NudgeExclusion != nil)
	// Launch in the row's recorded absolute cwd, routed through resolveCwd: an absolute recorded
	// cwd is returned verbatim (the normal path), while an (unexpected) empty recorded cwd falls
	// back to the env.cwd default rather than launching in "", keeping resolveCwd the single
	// resolution point. The row keeps entry.Cwd as recorded; a later report
	// fold may update it to a mid-session cd (WK-02).
	fellBack, err := m.launcher.LaunchSession(name, entry.SessionId, m.resolveCwd(entry.Cwd), nudge)
	if err != nil {
		return contracts.SessionEntry{}, err
	}
	// The fresh fallback runs a new conversation: the id the resume could not load is stale, and
	// blanking it is what lets the fallback's own `startup` report fold (nestedStart).
	if fellBack {
		entry.SessionId = ""
	}

	// Survived (LaunchSession already did the resume->fresh-fallback). Keep the slot, force
	// running, fold any report the hook left in the holder (PATH 2c).
	entry.Status = contracts.SessionRegistryStatusRunning
	if entry.LastActivityAt.IsZero() {
		entry.LastActivityAt = m.now().UTC()
	}
	if report, ok := m.holder.Read(name); ok {
		FoldReport(&entry, report)
	}
	return m.upsert(state, entry)
}

// upsert writes the entry into state (replacing the same-named entry or appending) and
// persists. Caller must hold the mutex.
func (m *Manager) upsert(state *contracts.RuntimeState, entry contracts.SessionEntry) (contracts.SessionEntry, error) {
	idx := findIndex(*state, entry.Name)
	if idx < 0 {
		state.Sessions = append(state.Sessions, entry)
	} else {
		state.Sessions[idx] = entry
	}
	if err := m.write(*state, "op", "restore", "name", entry.Name); err != nil {
		return contracts.SessionEntry{}, err
	}
	return entry, nil
}

// --- list (registry reconciled against live tmux) ---

// List returns the registry reconciled against live tmux: each SessionView's state is derived
// purely from tmux liveness (alive => running, dead => stopped); the persisted was-running is
// NEVER surfaced. lastActivityAt, the title and working are all derived here — none is a
// localhost-only enrichment: each field means the same thing on every surface, so the surface-③
// pod-IP list carries the same title the localhost list does and it travels north through the
// controller to the bot and the MCP adapter (slice 126). An empty registry yields an empty
// (non-nil) slice. This list is never a response body of its own — drive.Coordinator.List, the
// cross-kind merge behind surface ③, is its only consumer — so the wire shape of the empty case is
// stated there.
//
// The registry read + tmux-liveness snapshot happen under m.mu (listTargets); the per-entry
// transcript reads and the status-directory read happen after it is RELEASED, so this path never
// holds the mutex across file I/O (WK-08) — the same snapshot-then-enrich shape as ListLocal. Views
// keep registry order (the surface-③ list is unordered; the cross-kind coordinator sorts the merged
// list by name).
func (m *Manager) List() contracts.SessionListResponse {
	return contracts.SessionListResponse{Sessions: m.listViews()}
}

// liveView derives the live SessionView for an entry exactly as List does: state from tmux
// liveness (alive => running, dead => stopped), was-running never surfaced. Its LastActivityAt
// carries the row's STORED timestamp — the fallback, not the answer — and its Title is left empty;
// the enrich step derives both off the lock. It builds the base view; it does not derive. Caller
// must hold the mutex.
func (m *Manager) liveView(s contracts.SessionEntry) contracts.SessionView {
	state := contracts.SessionStateStopped
	if m.launcher.TmuxAlive(s.Name) {
		state = contracts.SessionStateRunning
	}
	return contracts.SessionView{
		Name:           s.Name,
		State:          state,
		Mode:           contracts.SessionModeInteractive,
		Cwd:            s.Cwd,
		LastActivityAt: s.LastActivityAt,
	}
}

// enrichTarget pairs a base live view (snapshotted under m.mu) with the entry's sessionId (the only
// transcript key not carried on the view; name + cwd ride on the view), so both list paths can do
// their transcript reads — the lastActivityAt and title derivations — OFF the manager mutex from a
// consistent snapshot (WK-08).
type enrichTarget struct {
	view      contracts.SessionView
	sessionId string
}

// enrich derives the base view's two transcript-derived fields and its working verdict.
// lastActivityAt: the instant of the last MESSAGE RECORD in the transcript (never the file's mtime —
// D164), or the stored timestamp itself as the fallback (the base view already carries it, so the
// fallback needs no separate field). Title: Claude's own resume-list title, else the session name
// (title.go — never empty). Working: the list's status-directory snapshot says the row's
// conversation is busy or shell, and its tmux is alive; an attached tmux client plays no part. It
// is the SINGLE enrich step every interactive view path runs, which is what makes these fields mean
// the same thing on all of them. Caller must NOT hold m.mu — these are the transcript reads.
func (m *Manager) enrich(tg enrichTarget, status claudeActivity) contracts.SessionView {
	v := tg.view
	v.LastActivityAt = m.activity.LastActivity(tg.sessionId, v.Cwd, v.LastActivityAt)
	v.Title = m.titler.Title(v.Name, tg.sessionId, v.Cwd)
	v.Working = v.State == contracts.SessionStateRunning && status.isWorking(tg.sessionId)
	return v
}

// ListLocal is the localhost list: the same views as List — the same tmux-liveness snapshot and
// the same off-lock enrichment (lastActivityAt, title, working) — differing in ORDER ONLY,
// MOST-RECENTLY-ACTIVE FIRST (so the picker renders in picker order from one call). Ties keep the
// snapshot's registry order (the sort is stable).
//
// The base views (incl. TmuxAlive) + per-entry transcript keys are snapshotted under the mutex
// (listTargets), the mutex is then RELEASED, and both transcript reads — the lastActivityAt and
// title derivations — and the status-directory read are computed off it, so the file I/O never
// holds m.mu (WK-08).
// The sort runs off the lock too, and keys on the DERIVED lastActivityAt: the list must be
// ordered by what it displays, not by the stored timestamp it fell back from.
//
// COST: every list path performs two transcript reads per session — the bounded tail scan for
// lastActivityAt (≤ transcriptTailBytes, every call) and the title derivation, which is a stat
// when its (mtime, size) memo is warm and a whole-file read only when the transcript changed
// (title.go). Neither holds the lock, so the cost is this caller's latency, never contention. The
// reads are left separate because folding an uncached bounded read into a memoized whole-file one
// would give one of the two the wrong caching behavior. Accepted deliberately; measure before
// folding. On top of those, every list reads Claude's whole status directory once — a listing plus
// one small read and parse per file — and that directory is the fleet's shared one, holding a file
// per live `claude` process in every env pod: the cost grows with the fleet's live processes, not
// with this env's sessions.
func (m *Manager) ListLocal() contracts.SessionListResponse {
	views := m.listViews()
	sort.SliceStable(views, func(i, j int) bool {
		return views[i].LastActivityAt.After(views[j].LastActivityAt)
	})
	return contracts.SessionListResponse{Sessions: views}
}

// listViews is both list paths' shared body: the locked snapshot (listTargets), then — off the lock —
// ONE status-directory snapshot consulted for every row (the reader's own rule; claudestatus.go) and
// the per-row enrich, in registry order.
func (m *Manager) listViews() []contracts.SessionView {
	targets := m.listTargets()
	status := listClaudeActivity(m.cfg.Home)
	views := make([]contracts.SessionView, 0, len(targets))
	for _, tg := range targets {
		views = append(views, m.enrich(tg, status))
	}
	return views
}

// listTargets snapshots the base live views (incl. TmuxAlive) + per-entry transcript keys under the
// mutex, in registry order — it does NOT sort, because the sort key (the derived lastActivityAt) is
// not known until the caller has enriched off the lock. The lock is released by defer so a panic in
// read()/liveView() never leaks m.mu. Shared by both list paths through listViews, so the snapshot
// rule is one rule.
func (m *Manager) listTargets() []enrichTarget {
	m.mu.Lock()
	defer m.mu.Unlock()

	state := m.read()
	targets := make([]enrichTarget, 0, len(state.Sessions))
	for _, s := range state.Sessions {
		targets = append(targets, enrichTarget{view: m.liveView(s), sessionId: s.SessionId})
	}
	return targets
}

// --- the turn-boundary fold (derived display fields onto the registry) ---

// FoldDisplayFields folds every interactive row's DERIVED display fields onto the registry — the
// title derivation (its own result plus the transcript stat it was taken at) and lastActivityAt —
// and reports whether it actually wrote. It is the turn-boundary route's body: a Claude turn has
// started or resolved, so both values may have moved, and the row is where they outlive the pod.
//
// It is snapshot-derive-persist, the list paths' shape with a write on the end: the registry read
// happens under m.mu (foldTargets), the transcript reads run with the mutex RELEASED (WK-08), and
// the compare + write take it again on a FRESHLY re-read registry (persistFold) — so a create,
// stop, report fold or restore that landed in the gap is carried forward rather than clobbered by
// the snapshot this fold derived from.
//
// The caller's contract is the D126 one: a false means nothing was persisted and therefore nothing
// poked, so the caller owes the controller the freshness signal itself.
func (m *Manager) FoldDisplayFields() bool {
	targets := m.foldTargets()
	folds := make(map[string]foldResult, len(targets))
	for _, tg := range targets {
		f := foldResult{sessionId: tg.sessionId, cwd: tg.cwd}
		f.lastActivityAt = m.activity.LastActivity(tg.sessionId, tg.cwd, tg.lastActivityAt)
		f.derivation, f.derived = m.titler.Derive(tg.sessionId, tg.cwd)
		folds[tg.name] = f
	}
	return m.persistFold(folds)
}

// foldTarget is one row's fold input: the transcript keys plus the stored instant the lastActivityAt
// derivation falls back to. It carries no tmux liveness — the fold writes the registry rather than a
// view, so it costs no TmuxAlive call per row.
type foldTarget struct {
	name           string
	sessionId      string
	cwd            string
	lastActivityAt time.Time
}

// foldResult is one row's derived display fields, keyed back to the row by name. sessionId and cwd
// are the transcript keys the derivation was taken under: persistFold requires both to still match
// the re-read row, so a derivation is never written onto a row that moved to a different transcript
// while it ran. derived is Derive's second return — false means the transcript could not be stat'd
// at all, so this fold has no stat pair to store.
type foldResult struct {
	sessionId      string
	cwd            string
	lastActivityAt time.Time
	derivation     TitleDerivation
	derived        bool
}

// foldTargets snapshots every row's fold input under m.mu, in registry order. The lock is released
// by defer so a panic in read() never leaks it. Caller must NOT hold the mutex.
func (m *Manager) foldTargets() []foldTarget {
	m.mu.Lock()
	defer m.mu.Unlock()

	state := m.read()
	targets := make([]foldTarget, 0, len(state.Sessions))
	for _, s := range state.Sessions {
		targets = append(targets, foldTarget{name: s.Name, sessionId: s.SessionId, cwd: s.Cwd, lastActivityAt: s.LastActivityAt})
	}
	return targets
}

// persistFold applies the off-lock derivations to a freshly re-read registry and persists ONCE,
// reporting whether it wrote. It writes only where a row's stored values actually moved: an idle
// turn boundary — a transcript whose derivation resolves what the row already holds — costs a
// stat per row and no write at all.
//
// It declines outright under the shutdown mark, the same discipline restoreRow keeps, which is what
// makes the SIGTERM flip the LAST registry mutation of the pod's lifetime even when a hook lands
// during tmux teardown. That decline is the only thing it logs: a successful fold is the routine
// per-turn case, and one line per boundary per session would drown the log the rarer registry
// mutations are read in. Caller must NOT hold the mutex.
func (m *Manager) persistFold(folds map[string]foldResult) bool {
	m.mu.Lock()
	defer m.mu.Unlock()

	if m.shuttingDown {
		slog.Info("pod is shutting down; folding no display fields")
		return false
	}

	state := m.read()
	moved := 0
	for i := range state.Sessions {
		f, ok := folds[state.Sessions[i].Name]
		if !ok || f.sessionId != state.Sessions[i].SessionId || f.cwd != state.Sessions[i].Cwd {
			continue
		}
		if applyFold(&state.Sessions[i], f) {
			moved++
		}
	}
	if moved == 0 {
		return false
	}
	// The sole writer logs a failed persist; the fold is simply dropped, and reporting false hands
	// the caller back the poke this write would have fired.
	if err := m.write(state, "op", "fold-display", "rows", moved); err != nil {
		return false
	}
	return true
}

// applyFold writes one row's derived display fields and reports whether anything moved.
//
// The title stored is the DERIVATION's own result: absent where the chain resolved no label, never
// Title's name substitution — the reader applies that, so a rename moves the fallback without
// touching the row. The stat pair is written whenever the transcript could be stat'd, title or no
// title, which is what makes the boot seed exact: a derivation that resolved nothing is still a
// derivation the next process can skip re-paying. A transcript that could not be stat'd at all
// leaves the stored derivation standing — it is the last one that was real. Caller must hold the
// mutex.
func applyFold(e *contracts.SessionEntry, f foldResult) bool {
	moved := false
	if !e.LastActivityAt.Equal(f.lastActivityAt) {
		e.LastActivityAt = f.lastActivityAt
		moved = true
	}
	if !f.derived {
		return moved
	}
	if title := f.derivation.Title; title == "" {
		if e.Title != nil {
			e.Title = nil
			moved = true
		}
	} else if e.Title == nil || *e.Title != title {
		e.Title = &title
		moved = true
	}
	mtime := f.derivation.Mtime.UTC()
	if e.TranscriptMtime == nil || !e.TranscriptMtime.Equal(mtime) {
		e.TranscriptMtime = &mtime
		moved = true
	}
	size := int(f.derivation.Size)
	if e.TranscriptSize == nil || *e.TranscriptSize != size {
		e.TranscriptSize = &size
		moved = true
	}
	return moved
}

// SeedTitleMemo primes the in-memory title memo from the derivations the registry's rows carry, so
// the whole-file transcript parse a title costs is paid once per transcript rather than once per
// POD: without it the first /status pull after a boot restore re-parses every restored session's
// conversation from scratch. Called once at startup, before the setup goroutine runs.
//
// A row missing either half of the stat pair cannot be qualified and is left to re-derive. It takes
// m.mu for the registry read and seeds under it: Seed touches only the titler's own mutex and reads
// no transcript, so this is not a WK-08 file read under the manager lock. Caller must NOT hold the
// mutex.
func (m *Manager) SeedTitleMemo() {
	m.mu.Lock()
	defer m.mu.Unlock()

	seeded := 0
	for _, s := range m.read().Sessions {
		if s.TranscriptMtime == nil || s.TranscriptSize == nil {
			continue
		}
		title := ""
		if s.Title != nil {
			title = *s.Title
		}
		m.titler.Seed(s.SessionId, s.Cwd, TitleDerivation{Mtime: *s.TranscriptMtime, Size: int64(*s.TranscriptSize), Title: title})
		seeded++
	}
	slog.Info("seeded the title memo from the registry", "rows", seeded)
}

// Status returns the unified status snapshot for an INTERACTIVE session (the cross-kind coordinator
// dispatches a headless name to the engine instead). It carries the kind-agnostic fields
// (name/mode=interactive/cwd/lastActivityAt/title) plus the interactive-only `attached` — whether a
// tmux client is attached, from the daemon-side attach detection (the injected TmuxAttached seam).
// An unknown name returns ErrUnknownSession (the server maps it to 404). No headless fields are set.
//
// Like both list paths it is snapshot-then-enrich: the registry read + attach detection run under
// m.mu (statusTarget), then the mutex is RELEASED and lastActivityAt + the title are derived from
// the transcript off it (WK-08) — through the SAME derivations the lists use, so `kc session
// status` and the list can never disagree about when a session was last active or what it is
// called.
func (m *Manager) Status(name string) (contracts.StatusSnapshot, error) {
	snap, sessionId, err := m.statusTarget(name)
	if err != nil {
		return contracts.StatusSnapshot{}, err
	}
	snap.LastActivityAt = m.activity.LastActivity(sessionId, snap.Cwd, snap.LastActivityAt)
	snap.Title = m.titler.Title(snap.Name, sessionId, snap.Cwd)
	return snap, nil
}

// statusTarget snapshots the interactive status fields under the mutex and returns them alongside
// the entry's sessionId (the transcript key the snapshot does not carry on an interactive view —
// the wire field is headless-only), so Status derives lastActivityAt and the title off the lock.
// The returned snapshot's LastActivityAt is the row's STORED timestamp — the fallback the
// derivation is handed — and its Title is left empty for Status to fill. Returns ErrUnknownSession
// for an untracked name.
func (m *Manager) statusTarget(name string) (contracts.StatusSnapshot, string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()

	state := m.read()
	idx := findIndex(state, name)
	if idx < 0 {
		return contracts.StatusSnapshot{}, "", ErrUnknownSession
	}
	entry := state.Sessions[idx]
	attached := m.launcher.TmuxAttached(name)
	return contracts.StatusSnapshot{
		Name:           entry.Name,
		Mode:           contracts.SessionModeInteractive,
		Cwd:            entry.Cwd,
		LastActivityAt: entry.LastActivityAt,
		Attached:       &attached,
	}, entry.SessionId, nil
}

// --- status machine: SIGTERM flip + monitor ---

// FlipRunningToWasRunning flips ALL running entries to was-running and persists the registry.
// It is the SIGTERM transaction body, called BEFORE any session is torn down so the disk
// reflects the pod-shutdown intent; the monitor's in-lock re-check then refuses to reap a
// was-running entry. A persist failure is logged by the sole writer (path + error + the shutdown
// framing) and returned; the caller continues shutting down best-effort without logging it again.
//
// It is also the AUTHORITATIVE capture of each session's restore-nudge evidence: `claude` is still
// alive in its tmux pane here, so its status file is present and CURRENT. Every row the flip covers
// gets a FRESH verdict, so none is left carrying a claim from an earlier pod lifetime. Its reach is
// exactly the rows THIS pod has running — the ones this boot relaunched and the ones created on it,
// each with a live `claude` behind it; because beginRestore persists the crash path as was-running
// before the first relaunch, a row the restore never reached is not re-verdicted over a status
// directory those relaunches have swept.
//
// It re-infers status and the was-working verdict alone. A row's queued nudge is a request the
// session made rather than evidence this pod can re-establish, so the flip leaves it standing and it
// fires at the next boot.
//
// Raising the shutdown mark under the same lock is what makes it the LAST registry mutation of the
// pod's lifetime: the boot restore, which runs in a goroutine no shutdown cancels, reads the mark at
// each of its own write points and stops there.
func (m *Manager) FlipRunningToWasRunning() error {
	m.mu.Lock()
	defer m.mu.Unlock()

	m.shuttingDown = true

	activity := readClaudeActivity(m.cfg.Home)
	state := m.read()
	count := 0
	for i := range state.Sessions {
		if state.Sessions[i].Status == contracts.SessionRegistryStatusRunning {
			state.Sessions[i].Status = contracts.SessionRegistryStatusWasRunning
			recordEvidence(&state.Sessions[i], activity.evidence(state.Sessions[i].Name, state.Sessions[i].SessionId))
			count++
		}
	}
	slog.Info("received SIGTERM; flipping running sessions to was-running", "count", count)
	return m.write(state, "op", "sigterm-flip")
}

// reapDead removes a tracked session that has ended in tmux IF AND ONLY IF its persisted
// status is still running AND it is not (re-)alive in tmux. Both the status re-read and the tmux
// LIVENESS re-check happen INSIDE the lock (the in-lock re-checks are the real guard, M2): a
// was-running entry is never reaped, even if it was sampled running lock-free, because the in-lock
// re-read sees the SIGTERM flip; and a relaunch that went live between the lock-free
// dead-sample and the reap survives, because the in-lock TmuxAlive re-check sees it alive (WK-06).
// Caller must NOT hold the lock.
//
// It reports whether it actually REMOVED the row. That makes this one locked decision the arbiter of
// "was this a genuine death?" for callers that sampled liveness outside the lock: a false means the
// row was already gone (a Stop removed it), or the name went re-alive (a restore relaunched it), or the
// pod is shutting down (was-running) — none of which is a session dying on its own. watchLaunch keys
// its death log off it; monitorTick ignores it (a reaper has nothing to say either way).
func (m *Manager) reapDead(name string) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()

	state := m.read()
	idx := findIndex(state, name)
	if idx < 0 {
		return false, nil // already gone
	}
	if state.Sessions[idx].Status != contracts.SessionRegistryStatusRunning {
		return false, nil // was-running: pod shutdown — keep for next-boot restore
	}
	if m.launcher.TmuxAlive(name) {
		return false, nil // re-alive in the gap (a relaunch went live) — never reap a live session (WK-06)
	}
	state.Sessions = append(state.Sessions[:idx], state.Sessions[idx+1:]...)
	if err := m.write(state, "op", "reap", "name", name); err != nil {
		return false, err
	}
	m.holder.Clear(name)
	slog.Info("session ended; removed from registry", "name", name)
	return true, nil
}

// trackedNames returns the current registry names (a lock-free-safe snapshot under the lock).
func (m *Manager) trackedNames() []string {
	m.mu.Lock()
	defer m.mu.Unlock()
	state := m.read()
	names := make([]string, 0, len(state.Sessions))
	for _, s := range state.Sessions {
		names = append(names, s.Name)
	}
	return names
}

// monitorTick samples tmux liveness LOCK-FREE for every tracked session, then for each session
// sampled dead performs the status-re-check-and-delete as one atomic critical section (reapDead).
// reapDead's only failure mode is a failed registry persist, which the sole writer has already logged
// (registry path + error + the reap framing); the loop swallows it — never logging it a second time —
// and moves on to the next tracked session, as a background loop must. It ignores the reaped flag too:
// reapDead already logs the removal it made, and a reaper has nothing to add about the ones it
// declined (that distinction only matters to watchLaunch, which reports a launch death).
func (m *Manager) monitorTick() {
	for _, name := range m.trackedNames() {
		if m.launcher.TmuxAlive(name) { // lock-free liveness sample (advisory)
			continue
		}
		_, _ = m.reapDead(name)
	}
}

// RunMonitor runs the reaper on MonitorInterval until ctx is cancelled. It first WAITS on the
// restore gate (WK-07): the monitor does not reap against the registry until RestoreAll has completed
// successfully, so an unclean-shutdown registry (status=running, no tmux) survives to be restored
// rather than being reaped on the first tick into an empty registry. The gate wait selects against
// ctx.Done() so a shutdown before the gate ever opens returns cleanly with no goroutine leak. It is
// started from main.go and stopped FIRST in the SIGTERM path so no tick overlaps the flip
// (belt-and-braces; the in-lock re-checks are the real guard).
func (m *Manager) RunMonitor(ctx context.Context) {
	select {
	case <-ctx.Done():
		return // shutdown before RestoreAll ever opened the gate — no leak
	case <-m.restoreGate:
	}
	ticker := time.NewTicker(MonitorInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			m.monitorTick()
		}
	}
}

// ErrUnknownSession is returned by Status for an unknown name; surface-③ maps it to 404.
var ErrUnknownSession = errors.New("unknown session")

// IsUnknownSession reports whether err is the unknown-session sentinel (surface-③ 404 mapping).
func IsUnknownSession(err error) bool { return errors.Is(err, ErrUnknownSession) }

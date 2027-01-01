package headless

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/fleetmcp"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// IdleTTL is the headless idle-reaper window (slice 075): a session with no request for this long is
// reaped (process teardown + drop the list entry + delete the on-disk log).
const IdleTTL = time.Hour

// reapInterval is how often the background reaper samples for idle sessions. It is the reaper's own
// cadence — lagging the 1h boundary by a minute is fine.
const reapInterval = time.Minute

// deliveryQuietWindow bounds ONE ambiguous end and nothing else: the stream has gone silent since a
// `result` with no turn opened after it, no task is still running, and a `result` is still owed — for
// a completion the CLI never delivered, or for a message the running turn took in, whose charge no
// result pays (turnTracker.awaitingDelivery). It is not a turn timeout — a turn with work outstanding
// is never resolved by it, and a turn that owes nothing resolves on its result. The margin is read
// off the captures, where the whole delivery turn measures 1.8-8.6 s.
const deliveryQuietWindow = 30 * time.Second

// ErrUnknownSession is returned for an unknown (or non-headless) name; the HTTP layer maps it to 404.
// ErrBusy refuses a send to a session with a turn in flight, save an opted-in one that turn still
// takes in (Send); the HTTP layer maps it to 409 session-busy.
var (
	ErrUnknownSession = errors.New("unknown headless session")
	ErrBusy           = errors.New("session busy")
)

// IsUnknownSession reports whether err is the unknown-session sentinel (404 mapping).
func IsUnknownSession(err error) bool { return errors.Is(err, ErrUnknownSession) }

// IsBusy reports whether err is the send-to-busy sentinel (409 session-busy mapping).
func IsBusy(err error) bool { return errors.Is(err, ErrBusy) }

// EventKind names a response-stream frame (the SSE `event:` field Task 03 frames it as).
type EventKind string

const (
	EventLog        EventKind = "log"
	EventMessage    EventKind = "message"
	EventRaw        EventKind = "raw"
	EventResult     EventKind = "result"
	EventIncomplete EventKind = "incomplete"
)

// Event is one response-stream frame. Kind selects which payload field is meaningful: Log for a log
// event (a condensed line + its post-line byte offset), Message for a message event (one main-thread
// assistant message's whole text, its final flag, its turn + its post-line byte offset), Raw for a
// raw event (one raw-file line + its post-line byte offset), Result for the terminal turn result
// (the monotonic turn + outcome), Status for the bounded-poll `incomplete` end marker (the current
// HeadlessStatus scalar).
type Event struct {
	Kind    EventKind
	Log     contracts.LogEvent
	Message contracts.MessageEvent
	Raw     RawFrame
	Result  contracts.ResultEvent
	Status  contracts.HeadlessStatus
}

// RawTagNudge tags the `result` line of the turn known to answer the worker's nudge.
const RawTagNudge = "nudge"

// RawFrame is one line of a session's raw file, as `claude` printed it, the raw-file byte offset
// after that line (the raw stream's reconnect cursor), and the line's tag: RawTagNudge, or empty on
// every other line. The tag is no part of the line or of the raw file.
type RawFrame struct {
	Line   string
	Offset int
	Tag    string
}

// sessionState is one headless session's in-memory state (process-lifetime; never persisted, does
// not survive a pod restart). Every field is guarded by Engine.mu.
type sessionState struct {
	name   string
	cwd    string
	agent  *string
	model  *string
	effort *string

	// env is the create-supplied pass-through NAME=VALUE list, merged onto the worker's own process
	// env at every turn's spawn (buildEnv), so it persists across turns rather than being first-turn-only.
	env []string

	// disableSlashCommands, strictMCPConfig, enableCrossSessionMessaging and mcpConfig are the
	// create-supplied `claude` flag knobs, re-read at every turn's spawn (buildArgv) so they too
	// persist across turns.
	disableSlashCommands        bool
	strictMCPConfig             bool
	enableCrossSessionMessaging bool
	mcpConfig                   []string

	// disableFleetAdmin is re-read at every turn's spawn too: it drops the fleet registration
	// (turnMCPConfig) and the adapter's credential (buildEnv).
	disableFleetAdmin bool

	// scope is the write scope every turn's `claude` runs boxed in, resolved at create and rebuilt
	// into a fresh box at every spawn; nil for a session created without the sandbox knobs. scopeEnv
	// is its sandbox.ScopeEnvVar entry, and settings its turns' `--settings` value (boxSettings).
	scope    *sandbox.Scope
	scopeEnv string
	settings string

	// sessionID is the conversation this session is bound to and the id every spawn passes to
	// `--resume`: the create-supplied resume id, overwritten by the id each turn reports.
	sessionID string

	status contracts.HeadlessStatus
	turn   int

	// terminal is true when the last turn has resolved and result is buffered (retained until the
	// next send or end so a late/re-connecting reader still gets it). result is the buffered
	// terminal event.
	terminal bool
	result   *contracts.ResultEvent

	interruptRequested bool
	lastRequest        time.Time

	// joinable is whether the turn in flight still takes in a message an opted-in send writes into it:
	// set by the send that starts the turn, cleared by the turn's own decision that it is over
	// (decideOver). inbox is the messages taken in and not yet written, and arrived wakes the turn to
	// write them.
	joinable bool
	inbox    []string
	arrived  chan struct{}

	log  *logStore
	size int64 // on-disk condensed-log byte size == the latest LogEvent offset

	raw     *logStore
	rawSize int64 // on-disk raw-file byte size == the latest raw offset

	// rawNudge is the raw-file byte offset after each line tagged RawTagNudge, ascending. Append-only,
	// and appended in the critical section that appends the line, so a response stream reads a slice
	// it took under mu outside it.
	rawNudge []int64

	// notify is closed (and replaced) on every state change (log append, status flip, terminal), so
	// response streams and wake-on-idle waiters re-evaluate. Snapshotting it before waiting means a
	// concurrent change closes the snapshotted channel — no missed wakeup.
	notify chan struct{}

	proc       process
	turnCancel context.CancelFunc

	// detached is set (under mu) when the session is torn down (End / reap) so its name can be
	// released and reused. An in-flight runTurn goroutine still holds this *sessionState pointer and
	// keeps draining its dying process, so appendLog/finishTurn check this flag and become no-ops
	// once set — otherwise the orphaned turn would recreate the just-deleted log (logStore.append
	// re-creates on O_CREATE) and, if a fresh Create reused the freed name, write into the NEW
	// session's log and desync its offsets. The flag is set BEFORE the name is released, so no orphan
	// write can ever land after the name is handed to a new session.
	detached bool
}

// Engine is the headless session engine (slice 075). It owns the in-memory session set, the
// queue-less status machine, the on-disk condensed logs, and the idle reaper. Every state
// transition is serialized behind mu (the tmux Manager's idiom) so a concurrent
// send/interrupt/reap/stream can't race the status machine. Names come from the single cross-kind
// NameAuthority (shared with the tmux Manager, Task 03 wiring) — the engine never mints names behind
// an independent lock.
type Engine struct {
	cfg       *config.Config
	authority *session.NameAuthority

	mu       sync.Mutex
	sessions map[string]*sessionState

	// Injected seams (tests set them directly; production defaults in NewEngine).
	now     func() time.Time
	after   func(time.Duration) <-chan time.Time
	spawn   spawnFunc
	idleTTL time.Duration
	// titler derives each view's/snapshot's display title from the session's transcript (the
	// manager's shared seam; session.TitleDeriver). Every boundary that hands a SessionView or a
	// StatusSnapshot out of the engine derives it strictly OFF e.mu — a cold derivation is a
	// whole-file transcript read (WK-08's lock rule, stated for the manager, applies here
	// identically) — so each producer snapshots the transcript keys under the lock and titles the
	// result after releasing it. Overridable in tests so they never read a real transcript.
	titler session.TitleDeriver

	// statusSignal is the worker-status freshness poke (status-changed) — the SAME shared closure the
	// interactive manager's registry-write funnel fires, injected by main.go via SetStatusSignal
	// (NewEngine's signature stays stable; in-package tests set the field directly). It fires where
	// this engine knows its session SET changed (Create / End / ReapIdle), a turn started (Send) or
	// was interrupted (Interrupt), or a turn resolved (finishTurn) — the moves of a view's `working`
	// among them — so a headless session reaches the controller on the same terms an interactive one
	// does. It is NOT fired per streamed chunk (appendLog): a poke per chunk would be a storm.
	statusSignal func()
}

// NewEngine builds the engine over the env config (cwd resolution) and the shared name authority.
func NewEngine(cfg *config.Config, authority *session.NameAuthority) *Engine {
	return &Engine{
		cfg:          cfg,
		authority:    authority,
		sessions:     map[string]*sessionState{},
		now:          time.Now,
		after:        time.After,
		spawn:        osSpawn,
		idleTTL:      IdleTTL,
		titler:       session.NewTranscriptTitler(cfg),
		statusSignal: func() {},
	}
}

// SetStatusSignal wires the shared status-changed freshness closure (called once from main.go after
// NewEngine). NewEngine's signature stays stable; this is the production-only setter (in-package
// tests set the field directly, like spawn and titler).
func (e *Engine) SetStatusSignal(sig func()) {
	e.statusSignal = sig
}

// signal closes and replaces a session's notify channel, waking every response stream and
// wake-on-idle waiter. Caller holds mu.
func (e *Engine) signal(s *sessionState) {
	close(s.notify)
	s.notify = make(chan struct{})
}

// Create registers a headless session (status starting → idle) and allocates its empty condensed log
// and raw file; no subprocess is spawned yet. It returns the status snapshot (the assigned name;
// sessionId the `resume` id when one was given, else empty until the first turn). The name comes
// from the cross-kind authority so it never collides with a tmux session. A sandboxed create the
// worker cannot hold (ErrSandboxUnavailable, ErrInvalidScope) creates nothing.
func (e *Engine) Create(req contracts.HeadlessCreateRequest) (contracts.StatusSnapshot, error) {
	cwd := e.cfg.LaunchCwd()
	if req.Cwd != nil && *req.Cwd != "" {
		cwd = config.ResolveLaunchCwd(e.cfg.WorkRoot, *req.Cwd)
	}
	scope, err := e.resolveScope(req, cwd)
	if err != nil {
		return contracts.StatusSnapshot{}, err
	}
	var scopeEnv, settings string
	if scope != nil {
		if scopeEnv, err = scopeEnvEntry(*scope); err != nil {
			return contracts.StatusSnapshot{}, err
		}
		if settings, err = boxSettings(req.EnableCrossSessionMessaging); err != nil {
			return contracts.StatusSnapshot{}, err
		}
	}

	name := e.authority.Allocate(contracts.SessionModeHeadless)
	log, err := newLogStore(name)
	if err != nil {
		e.authority.Release(name)
		return contracts.StatusSnapshot{}, err
	}
	raw, err := newRawStore(name)
	if err != nil {
		if rmErr := log.remove(); rmErr != nil {
			slog.Error("headless log delete failed", "name", name, "error", rmErr)
		}
		e.authority.Release(name)
		return contracts.StatusSnapshot{}, err
	}

	s := &sessionState{
		name:                        name,
		cwd:                         cwd,
		agent:                       req.Agent,
		model:                       req.Model,
		effort:                      req.ReasoningEffort,
		env:                         req.Env,
		disableSlashCommands:        req.DisableSlashCommands,
		strictMCPConfig:             req.StrictMcpConfig,
		enableCrossSessionMessaging: req.EnableCrossSessionMessaging,
		mcpConfig:                   req.McpConfig,
		disableFleetAdmin:           req.DisableFleetAdmin,
		scope:                       scope,
		scopeEnv:                    scopeEnv,
		settings:                    settings,
		status:                      contracts.HeadlessStatusIdle,
		lastRequest:                 e.now(),
		log:                         log,
		raw:                         raw,
		notify:                      make(chan struct{}),
	}
	if req.Resume != nil {
		s.sessionID = *req.Resume
	}

	e.mu.Lock()
	e.sessions[name] = s
	snap := e.snapshotLocked(s)
	e.mu.Unlock()

	slog.Info("headless session created", "name", name, "cwd", cwd)
	// The entry is in the map before the poke fires, so a controller re-reading /status in response
	// always sees the new session.
	e.statusSignal()
	return e.titled(snap), nil
}

// Send delivers one message to a session. To an idle or errored session it starts a turn: status
// flips to busy SYNCHRONOUSLY, the buffered result is reset, the controller is poked and the turn
// goroutine started — returning immediately (the send/response split). midTurn is the sender's
// opt-in to a busy session taking the message into its turn in flight (joinLocked). Any other send to
// a session with a turn in flight is ErrBusy, never an enqueue. An unknown name is ErrUnknownSession.
func (e *Engine) Send(name, message string, midTurn bool) error {
	e.mu.Lock()
	s, ok := e.sessions[name]
	if !ok {
		e.mu.Unlock()
		return ErrUnknownSession
	}
	s.lastRequest = e.now()
	if midTurn && e.joinLocked(s, message) {
		e.mu.Unlock()
		return nil
	}
	if s.status != contracts.HeadlessStatusIdle && s.status != contracts.HeadlessStatusError {
		e.mu.Unlock()
		return ErrBusy
	}

	s.status = contracts.HeadlessStatusBusy
	s.terminal = false
	s.result = nil
	s.interruptRequested = false
	s.joinable = true
	s.inbox = nil
	arrived := make(chan struct{}, 1)
	s.arrived = arrived
	turnCtx, cancel := context.WithCancel(context.Background())
	s.turnCancel = cancel

	argv := buildArgv(argvOptions{
		resume:                      s.sessionID,
		agent:                       s.agent,
		model:                       s.model,
		effort:                      s.effort,
		disableSlashCommands:        s.disableSlashCommands,
		strictMCPConfig:             s.strictMCPConfig,
		enableCrossSessionMessaging: s.enableCrossSessionMessaging,
		boxSettings:                 s.settings,
		mcpConfig:                   e.turnMCPConfig(s),
	})
	cwd := s.cwd
	envOpts := envOptions{passthrough: s.env, disableFleetAdmin: s.disableFleetAdmin, scope: s.scopeEnv}
	scope := s.scope
	turn := s.turn + 1 // the number finishTurn stamps on this turn's result
	e.signal(s)
	e.mu.Unlock()

	e.statusSignal()
	go e.runTurn(s, turnCtx, argv, cwd, envOpts, scope, message, turn, arrived)
	return nil
}

// joinLocked takes a message into a busy session's turn when the turn has not yet decided it is
// over, and wakes the turn to write it; it reports whether it did. Caller holds mu.
func (e *Engine) joinLocked(s *sessionState, message string) bool {
	if s.status != contracts.HeadlessStatusBusy || !s.joinable {
		return false
	}
	s.inbox = append(s.inbox, message)
	select {
	case s.arrived <- struct{}{}:
	default: // a wake is already pending, and the turn writes the whole inbox on it
	}
	return true
}

// turnMCPConfig is the `--mcp-config` list a turn carries: in a granted environment the `fleetAdmin`
// registration leads the create-supplied values, so a headless session reaches the fleet exactly as
// an interactive one does. strictMCPConfig keeps it: `--strict-mcp-config` ignores what is not
// passed as `--mcp-config`, and this is. disableFleetAdmin alone gives it up, and buildEnv strips the
// adapter's credential from the turn's environment too. It adds no registration where the
// environment holds no grant.
func (e *Engine) turnMCPConfig(s *sessionState) []string {
	fleet := fleetmcp.ConfigPath(e.cfg)
	if fleet == "" || s.disableFleetAdmin {
		return s.mcpConfig
	}
	return append([]string{fleet}, s.mcpConfig...)
}

// runTurn drives one turn: spawn claude, stream stdout → condense → append to the log and the raw
// file, write the messages taken into the turn, detect the terminal result, capture the session id,
// then close stdin/reap and resolve. Runs off the lock; only the per-line append, the inbox and the
// resolution touch mu (short critical sections). turn is the number the turn's message lines carry; a
// non-nil scope boxes the turn's `claude`; arrived is the session's wake for its inbox.
func (e *Engine) runTurn(s *sessionState, turnCtx context.Context, argv []string, cwd string, envOpts envOptions, scope *sandbox.Scope, message string, turn int, arrived <-chan struct{}) {
	proc, err := e.spawn(turnCtx, argv, cwd, buildEnv(envOpts), scope, message)
	if err != nil {
		e.finishTurn(s, "spawn failed: "+err.Error(), true)
		return
	}
	e.mu.Lock()
	s.proc = proc
	e.mu.Unlock()

	processor := newStreamProcessor(e.now)
	tracker := newTurnTracker()
	messages := newMessageSettler(turn)
	var result turnResult
	terminal := false

	lines := proc.Lines()
	for {
		// The turn is held open only by a result the CLI has not delivered (awaitingDelivery): resolve
		// it if the stream stays silent through the quiet window rather than parking the session
		// forever. Tasks the model left running hold it open (nudgeDue): on silence, ask the model once
		// per task to stop them or say it is waiting on them.
		quiet := tracker.awaitingDelivery()
		var window <-chan time.Time
		switch {
		case quiet:
			window = e.after(deliveryQuietWindow)
		case tracker.nudgeDue():
			window = e.after(nudgeQuietWindow)
		}
		var line string
		var open bool
		select {
		case line, open = <-lines:
		case <-arrived:
			e.writeMessages(s, proc, processor, tracker, e.takeInbox(s))
			continue
		case <-window:
			if !quiet {
				e.nudge(s, proc, processor, tracker.nudge())
				continue
			}
			if !e.decideOver(s, proc, processor, tracker, false) {
				continue
			}
			slog.Warn("headless turn resolved on the delivery quiet window", "name", s.name)
			terminal = true
		}
		if terminal {
			break
		}
		if !open {
			e.decideOver(s, proc, processor, tracker, true) // the process reached EOF without a terminal result
			break
		}
		// A message a line settles is logged ahead of the line's own condensed lines.
		var logged []string
		obj, _ := parseObj(line)
		if obj != nil {
			if sid := extractSessionID(obj); sid != "" {
				e.setSessionID(s, sid)
			}
			omit := tracker.omitsFromReply(obj)
			result.observe(obj, omit)
			logged = messages.observe(obj, omit, tracker)
		}
		var keep rawKeep
		terminal, keep = tracker.observeLine(obj)
		e.appendLog(s, rawLine(line, keep), append(logged, processor.processLine(line)...))
		if terminal {
			if e.decideOver(s, proc, processor, tracker, result.isError) {
				break
			}
			terminal = false
		}
	}

	if terminal {
		// Terminal result reached: close stdin so the still-alive process exits, reap it (SIGTERM
		// now + SIGKILL after the grace window bounds a lingering process), then drain any trailing
		// stdout to EOF so the reader goroutine exits. Post-terminal output reaches the raw file alone.
		_ = proc.CloseStdin()
		proc.Kill()
		for line := range proc.Lines() {
			obj, _ := parseObj(line)
			_, keep := tracker.observeLine(obj)
			e.appendLog(s, rawLine(line, keep), nil)
		}
	} else {
		// EOF without a terminal result: the process exited on its own (crash, or killed by an
		// interrupt). stdout is already drained (Lines() closed); reap and resolve as an error unless
		// it was an interrupt (finishTurn overrides isError for an interrupt).
		proc.Kill()
		if result.empty() {
			result.texts = []string{"session ended before a terminal result"}
		}
		result.isError = true
	}
	// Logged before finishTurn buffers the result, so every message frame precedes the result frame.
	e.appendLog(s, nil, messages.end(tracker))
	e.finishTurn(s, result.text(), result.isError)
}

// decideOver is the turn's decision that it is over, made under mu, so that a message is taken into
// the turn before it and counted in it, or refused busy after it. Messages taken in and not yet
// written are charged and written instead, and the turn goes on to collect their answer; it reports
// whether the turn is over. A final decision (an errored result, EOF) ends the turn whatever it took
// in, and that end is what its result reports.
func (e *Engine) decideOver(s *sessionState, proc process, processor *streamProcessor, tracker *turnTracker, final bool) bool {
	e.mu.Lock()
	inbox := s.inbox
	s.inbox = nil
	over := final || len(inbox) == 0
	if over {
		s.joinable = false
	}
	e.mu.Unlock()
	if over {
		return true
	}
	e.writeMessages(s, proc, processor, tracker, inbox)
	return false
}

// takeInbox returns the messages taken into the turn and not yet written.
func (e *Engine) takeInbox(s *sessionState) []string {
	e.mu.Lock()
	defer e.mu.Unlock()
	inbox := s.inbox
	s.inbox = nil
	return inbox
}

// writeMessages charges the turn for each message taken into it, logs it, and writes it into the
// open stdin, marked as its user's own.
func (e *Engine) writeMessages(s *sessionState, proc process, processor *streamProcessor, tracker *turnTracker, messages []string) {
	for _, message := range messages {
		tracker.message()
		e.appendLog(s, nil, []string{processor.receivedLine(message)})
		envelope, err := humanEnvelope(message)
		if err == nil {
			err = proc.WriteEnvelope(envelope)
		}
		if err != nil {
			slog.Error("headless message write failed", "name", s.name, "error", err)
		}
	}
}

// nudge writes the worker's nudge into the turn's open stdin and logs the tasks it names, so a
// reader of the send's log sees why the model took another turn.
func (e *Engine) nudge(s *sessionState, proc process, processor *streamProcessor, tasks []namedTask) {
	ids := make([]string, len(tasks))
	for i, k := range tasks {
		ids[i] = k.id
	}
	slog.Info("headless turn nudged", "name", s.name, "tasks", ids)
	e.appendLog(s, nil, []string{processor.nudgeLine(tasks)})
	envelope, err := userEnvelope(nudgeMessage(tasks))
	if err == nil {
		err = proc.WriteEnvelope(envelope)
	}
	if err != nil {
		slog.Error("headless nudge write failed", "name", s.name, "error", err)
	}
}

// finishTurn resolves a turn under the lock: increment the monotonic turn, buffer the result event
// (interrupted overrides isError), flip status to idle/error, cancel the turn ctx, and wake streams.
// Caller must NOT hold mu.
func (e *Engine) finishTurn(s *sessionState, resultText string, isError bool) {
	e.mu.Lock()
	defer e.mu.Unlock()

	if s.detached {
		return // the session was ended/reaped mid-turn; its name may already belong to a new session
	}

	interrupted := s.interruptRequested
	if interrupted {
		isError = false
	}

	s.turn++
	ev := contracts.ResultEvent{Turn: s.turn}
	if resultText != "" {
		ev.Result = &resultText
	}
	if isError {
		t := true
		ev.IsError = &t
	}
	if interrupted {
		t := true
		ev.Interrupted = &t
	}
	s.result = &ev
	s.terminal = true
	s.proc = nil
	// End the turn ctx so osSpawn's watcher goroutine returns with the turn instead of parking on
	// <-ctx.Done() for the daemon's lifetime. The process is already killed and drained on both
	// paths that have one, and Kill is killOnce-guarded, so the woken watcher kills nothing twice.
	if s.turnCancel != nil {
		s.turnCancel()
	}
	s.turnCancel = nil
	s.interruptRequested = false
	s.joinable = false
	s.inbox = nil
	s.lastRequest = e.now()
	if isError {
		s.status = contracts.HeadlessStatusError
	} else {
		s.status = contracts.HeadlessStatusIdle
	}
	e.signal(s)
	// The turn boundary the interactive kind gets from a Claude hook: this session's lastActivityAt
	// and derived title have just moved, so poke the controller. Fired under e.mu the way the manager
	// fires under m.mu — Forward is non-blocking, and a re-reading controller then observes the
	// resolved turn.
	e.statusSignal()
	slog.Info("headless turn resolved", "name", s.name, "turn", s.turn, "error", isError, "interrupted", interrupted)
}

// rawEntry is one stdout line the raw file keeps, and whether its frame is tagged RawTagNudge.
type rawEntry struct {
	line  string
	nudge bool
}

// rawLine is what one stdout line puts in the raw file: the line itself, or nothing when the raw file
// leaves it out.
func rawLine(line string, keep rawKeep) []rawEntry {
	if keep == rawOmitted {
		return nil
	}
	return []rawEntry{{line: line, nudge: keep == rawKeptNudge}}
}

// appendLog appends stdout lines to the raw file — the line alone, its tag recorded beside the file —
// and condensed lines to the condensed log, advances each file's cached byte size, resets the idle
// clock (turn activity), and wakes streams. A write error is logged and skipped (background-loop
// swallow, per code-style — the reaper deletes both files anyway).
func (e *Engine) appendLog(s *sessionState, raw []rawEntry, lines []string) {
	if len(raw) == 0 && len(lines) == 0 {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if s.detached {
		return // ended/reaped mid-turn: never re-create a deleted file or write under a reused name
	}
	for _, entry := range raw {
		n, err := s.raw.append(entry.line)
		if err != nil {
			slog.Error("headless raw append failed", "name", s.name, "error", err)
			continue
		}
		s.rawSize += int64(n)
		if entry.nudge {
			s.rawNudge = append(s.rawNudge, s.rawSize)
		}
	}
	for _, ln := range lines {
		n, err := s.log.append(ln)
		if err != nil {
			slog.Error("headless log append failed", "name", s.name, "error", err)
			continue
		}
		s.size += int64(n)
	}
	s.lastRequest = e.now()
	e.signal(s)
}

// setSessionID captures the stream-json session id for `--resume` continuity. The last id a turn
// reports wins, so a re-minted conversation replaces the create-supplied seed.
func (e *Engine) setSessionID(s *sessionState, id string) {
	e.mu.Lock()
	defer e.mu.Unlock()
	s.sessionID = id
}

// Interrupt kills the in-flight turn's process and marks the message interrupted (interrupting →
// idle once the turn goroutine resolves), poking the controller. It is a no-op-safe on an idle
// session, poking nothing. An unknown name is ErrUnknownSession.
func (e *Engine) Interrupt(name string) error {
	e.mu.Lock()
	s, ok := e.sessions[name]
	if !ok {
		e.mu.Unlock()
		return ErrUnknownSession
	}
	s.lastRequest = e.now()
	if s.status != contracts.HeadlessStatusBusy {
		e.mu.Unlock()
		return nil // idle-safe no-op (no in-flight message to interrupt)
	}
	s.status = contracts.HeadlessStatusInterrupting
	s.interruptRequested = true
	cancel := s.turnCancel
	proc := s.proc
	e.signal(s)
	e.mu.Unlock()

	e.statusSignal()
	if cancel != nil {
		cancel()
	}
	if proc != nil {
		proc.Kill()
	}
	return nil
}

// StreamResponse returns a channel of typed events (log / message / result / incomplete) for a
// session's response, replayed from the condensed log's byte offset and framed by Task 03 as SSE. The
// engine owns the event sequencing + offset bookkeeping. An unknown name is ErrUnknownSession. The
// returned channel is closed when the stream ends (terminal result, waitMs bound, or ctx cancel).
func (e *Engine) StreamResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan Event, error) {
	return e.openStream(ctx, name, waitMs, offset, condensedStream)
}

// StreamRawResponse is StreamResponse over the raw file: a raw event per raw-file line from the raw
// file's byte offset, then the same result or incomplete end.
func (e *Engine) StreamRawResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan Event, error) {
	return e.openStream(ctx, name, waitMs, offset, rawStream)
}

// streamSource is the file a response stream replays and the frame each of its lines becomes. file,
// its size and its nudge-tagged lines — the offset after each, ascending — are read under e.mu.
type streamSource struct {
	file  func(*sessionState) (file *logStore, size int64, nudge []int64)
	frame func(la lineAt, nudge bool) (Event, error)
}

var (
	condensedStream = streamSource{
		file:  func(s *sessionState) (*logStore, int64, []int64) { return s.log, s.size, nil },
		frame: func(la lineAt, _ bool) (Event, error) { return lineEvent(la) },
	}
	rawStream = streamSource{
		file: func(s *sessionState) (*logStore, int64, []int64) { return s.raw, s.rawSize, s.rawNudge },
		frame: func(la lineAt, nudge bool) (Event, error) {
			frame := RawFrame{Line: la.text, Offset: int(la.offset)}
			if nudge {
				frame.Tag = RawTagNudge
			}
			return Event{Kind: EventRaw, Raw: frame}, nil
		},
	}
)

func (e *Engine) openStream(ctx context.Context, name string, waitMs *int, offset int, src streamSource) (<-chan Event, error) {
	e.mu.Lock()
	s, ok := e.sessions[name]
	if !ok {
		e.mu.Unlock()
		return nil, ErrUnknownSession
	}
	s.lastRequest = e.now()
	e.mu.Unlock()

	out := make(chan Event)
	go e.streamLoop(ctx, s, waitMs, int64(offset), src, out)
	return out, nil
}

// streamLoop is the response streams' producer. It emits, in order: an event per line of src's file
// from `offset` up to the file's current size (replay), then live as the turn appends them, then the
// terminal result event — OR, if waitMs is set, ends at the bound with a non-terminal `incomplete`
// marker. A turn that already finished replays the file then delivers the buffered result
// immediately. ctx cancellation ends the stream promptly.
func (e *Engine) streamLoop(ctx context.Context, s *sessionState, waitMs *int, offset int64, src streamSource, out chan<- Event) {
	defer close(out)

	var waitCh <-chan time.Time
	if waitMs != nil {
		waitCh = e.after(time.Duration(*waitMs) * time.Millisecond)
	}

	for {
		e.mu.Lock()
		file, size, nudge := src.file(s)
		term := s.terminal
		res := s.result
		n := s.notify
		e.mu.Unlock()

		if size > offset {
			gone := false
			err := file.eachLine(offset, size, func(la lineAt) bool {
				_, tagged := slices.BinarySearch(nudge, la.offset)
				ev, err := src.frame(la, tagged)
				if err != nil {
					slog.Error("headless response line unreadable", "name", s.name, "error", err)
					return true
				}
				select {
				case out <- ev:
					return true
				case <-ctx.Done():
					gone = true
					return false
				}
			})
			if gone {
				return
			}
			if err != nil {
				slog.Error("headless response read failed", "name", s.name, "error", err)
			}
			offset = size
		}

		if term {
			if res != nil {
				select {
				case out <- Event{Kind: EventResult, Result: *res}:
				case <-ctx.Done():
				}
			}
			return
		}

		select {
		case <-ctx.Done():
			return
		case <-n:
			// state changed (append / terminal / status) — re-evaluate
		case <-waitCh:
			e.mu.Lock()
			status := s.status
			e.mu.Unlock()
			select {
			case out <- Event{Kind: EventIncomplete, Status: status}:
			case <-ctx.Done():
			}
			return
		}
	}
}

// GetLog reads the condensed log head/tail (condensed lines only: never raw JSON, never a message
// line). An unknown name is ErrUnknownSession.
func (e *Engine) GetLog(name string, head, tail int) (contracts.SessionLogResponse, error) {
	e.mu.Lock()
	s, ok := e.sessions[name]
	if !ok {
		e.mu.Unlock()
		return contracts.SessionLogResponse{}, ErrUnknownSession
	}
	s.lastRequest = e.now()
	log := s.log
	e.mu.Unlock()

	lines, err := log.headTail(head, tail)
	if err != nil {
		return contracts.SessionLogResponse{}, err
	}
	return contracts.SessionLogResponse{Lines: lines}, nil
}

// GetSession returns a status snapshot, optionally waiting up to waitMs for a busy session to go
// idle (wake-on-idle, handler-cancellable via ctx). An unknown name is ErrUnknownSession.
func (e *Engine) GetSession(ctx context.Context, name string, waitMs *int) (contracts.StatusSnapshot, error) {
	e.mu.Lock()
	s, ok := e.sessions[name]
	if !ok {
		e.mu.Unlock()
		return contracts.StatusSnapshot{}, ErrUnknownSession
	}
	s.lastRequest = e.now()
	snap := e.snapshotLocked(s)
	if waitMs == nil || snap.Status == nil || *snap.Status != contracts.HeadlessStatusBusy {
		e.mu.Unlock()
		return e.titled(snap), nil
	}
	n := s.notify
	e.mu.Unlock()

	waitCh := e.after(time.Duration(*waitMs) * time.Millisecond)
	for {
		select {
		case <-ctx.Done():
			return e.snapshot(s), nil
		case <-waitCh:
			return e.snapshot(s), nil
		case <-n:
			e.mu.Lock()
			snap = e.snapshotLocked(s)
			done := snap.Status == nil || *snap.Status != contracts.HeadlessStatusBusy
			n = s.notify
			e.mu.Unlock()
			if done {
				return e.titled(snap), nil
			}
		}
	}
}

// End tears down a session: kill any in-flight process, drop the entry, delete the condensed log and
// the raw file, and release the name. Idempotent — an unknown name is a no-op (returns nil).
func (e *Engine) End(name string) error {
	e.mu.Lock()
	s, ok := e.sessions[name]
	if !ok {
		e.mu.Unlock()
		return nil
	}
	s.status = contracts.HeadlessStatusEnded
	s.terminal = true // wake any live stream so it drains + closes rather than hanging
	s.detached = true // neutralise any in-flight turn's writes before the name is released (below)
	cancel := s.turnCancel
	proc := s.proc
	files := []*logStore{s.log, s.raw}
	delete(e.sessions, name)
	e.signal(s)
	e.mu.Unlock()

	if cancel != nil {
		cancel()
	}
	if proc != nil {
		proc.Kill()
	}
	for _, f := range files {
		if err := f.remove(); err != nil {
			slog.Error("headless log delete failed", "name", name, "path", f.path, "error", err)
		}
	}
	e.authority.Release(name)
	slog.Info("headless session ended", "name", name)
	e.statusSignal()
	return nil
}

// ListViews exposes the live headless sessions as SessionViews (mode = headless, state = running,
// working while a turn is in flight — busy or interrupting) for the cross-kind merge, sorted by name
// for a stable order. The base views are snapshotted under e.mu; the mutex is then RELEASED and each
// view's title is derived off it — the manager's snapshot-then-enrich shape, built here because the
// engine's other fields are all in-memory and never needed an off-lock step. Each view carries every key the derivation needs (name, cwd and the
// bound conversation id), so the enrich step reads nothing under the lock.
func (e *Engine) ListViews() []contracts.SessionView {
	e.mu.Lock()
	views := make([]contracts.SessionView, 0, len(e.sessions))
	for _, s := range e.sessions {
		v := contracts.SessionView{
			Name:           s.name,
			State:          contracts.SessionStateRunning,
			Mode:           contracts.SessionModeHeadless,
			Cwd:            s.cwd,
			LastActivityAt: s.lastRequest.UTC(),
			Working:        s.status == contracts.HeadlessStatusBusy || s.status == contracts.HeadlessStatusInterrupting,
		}
		if s.sessionID != "" {
			id := s.sessionID
			v.SessionId = &id
		}
		views = append(views, v)
	}
	e.mu.Unlock()

	for i := range views {
		sessionId := ""
		if views[i].SessionId != nil {
			sessionId = *views[i].SessionId
		}
		views[i].Title = e.titler.Title(views[i].Name, sessionId, views[i].Cwd)
	}
	sort.Slice(views, func(i, j int) bool { return views[i].Name < views[j].Name })
	return views
}

// TurnInFlight reports whether any headless session has a turn in flight — status busy or
// interrupting, the verdict ListViews projects as each row's `working`. It is the headless half of the
// environment's use.
func (e *Engine) TurnInFlight() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, s := range e.sessions {
		if s.status == contracts.HeadlessStatusBusy || s.status == contracts.HeadlessStatusInterrupting {
			return true
		}
	}
	return false
}

// LastMessage returns the newest of the sessions' own clocks — the instant each view carries as its
// lastActivityAt — zero with no session. A reaped session takes its clock with it.
func (e *Engine) LastMessage() time.Time {
	e.mu.Lock()
	defer e.mu.Unlock()
	var newest time.Time
	for _, s := range e.sessions {
		if s.lastRequest.After(newest) {
			newest = s.lastRequest
		}
	}
	return newest.UTC()
}

// snapshot builds a status snapshot for a session — the base under the lock, the title derived
// after it is released.
func (e *Engine) snapshot(s *sessionState) contracts.StatusSnapshot {
	e.mu.Lock()
	snap := e.snapshotLocked(s)
	e.mu.Unlock()
	return e.titled(snap)
}

// titled derives and attaches the snapshot's title. Caller must NOT hold e.mu — a cold derivation
// reads the whole transcript. The base snapshot itself carries every key the derivation needs
// (name, cwd, and the bound Claude sessionId — nil on a session with no conversation yet, which
// derives to the name), so no producer needs a second under-lock read.
func (e *Engine) titled(snap contracts.StatusSnapshot) contracts.StatusSnapshot {
	sessionId := ""
	if snap.SessionId != nil {
		sessionId = *snap.SessionId
	}
	snap.Title = e.titler.Title(snap.Name, sessionId, snap.Cwd)
	return snap
}

// snapshotLocked builds a status snapshot. Caller holds mu. Headless-only fields (status/turn/
// sessionId/agent/model) are set; interactive-only `attached` stays nil. Title is left empty —
// every caller derives it off the lock through titled; do not derive it here.
func (e *Engine) snapshotLocked(s *sessionState) contracts.StatusSnapshot {
	status := s.status
	turn := s.turn
	snap := contracts.StatusSnapshot{
		Name:           s.name,
		Mode:           contracts.SessionModeHeadless,
		Cwd:            s.cwd,
		LastActivityAt: s.lastRequest.UTC(),
		Status:         &status,
		Turn:           &turn,
		Agent:          s.agent,
		Model:          s.model,
	}
	if s.sessionID != "" {
		id := s.sessionID
		snap.SessionId = &id
	}
	return snap
}

// ReapIdle reaps every session idle for ≥ the idle TTL (per the injected clock): teardown + drop the
// entry + delete the condensed log and the raw file + release the name. A busy/interrupting session
// is never reaped (a turn is in flight — not reaped mid-turn); any request resets a session's idle
// clock.
func (e *Engine) ReapIdle() {
	e.mu.Lock()
	var reaped []*sessionState
	for name, s := range e.sessions {
		if s.status == contracts.HeadlessStatusBusy || s.status == contracts.HeadlessStatusInterrupting {
			continue
		}
		if e.now().Sub(s.lastRequest) >= e.idleTTL {
			s.status = contracts.HeadlessStatusEnded
			s.terminal = true
			s.detached = true // neutralise any in-flight turn's writes before the name is released
			delete(e.sessions, name)
			e.signal(s)
			reaped = append(reaped, s)
		}
	}
	e.mu.Unlock()

	for _, s := range reaped {
		if s.turnCancel != nil {
			s.turnCancel()
		}
		if s.proc != nil {
			s.proc.Kill()
		}
		for _, f := range []*logStore{s.log, s.raw} {
			if err := f.remove(); err != nil {
				slog.Error("headless reap: log delete failed", "name", s.name, "path", f.path, "error", err)
			}
		}
		e.authority.Release(s.name)
		slog.Info("headless session reaped (idle)", "name", s.name)
	}
	// One poke for the whole sweep — it is payload-less, so a batch needs no more — and none at all
	// for a sweep that reaped nothing.
	if len(reaped) > 0 {
		e.statusSignal()
	}
}

// RunReaper runs the idle reaper on reapInterval until ctx is cancelled. Task 03 / main.go starts it.
func (e *Engine) RunReaper(ctx context.Context) {
	ticker := time.NewTicker(reapInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			e.ReapIdle()
		}
	}
}

// parseObj parses one raw stream-json line into a map (false when the line is blank or not JSON).
func parseObj(line string) (map[string]any, bool) {
	line = strings.TrimSpace(line)
	if line == "" {
		return nil, false
	}
	var obj map[string]any
	if err := json.Unmarshal([]byte(line), &obj); err != nil {
		return nil, false
	}
	return obj, obj != nil
}

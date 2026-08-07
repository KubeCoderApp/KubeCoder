package session

import (
	"context"
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// fakeLauncher is a scripted launcher covering BOTH launch shapes the manager drives: the BLOCKING
// LaunchSession (Clear / restore — an error means "did not survive"), and the create path's
// OPTIMISTIC split, SpawnSession (an error means the tmux spawn itself failed) + AwaitSurvival (the
// background watch's settle-window poll, scripted per name through dies). Keeping spawn failure and
// death SEPARATELY scriptable is the point: they are different outcomes now (a failed spawn errors the
// create; a death after a good spawn does not).
type fakeLauncher struct {
	mu        sync.Mutex
	launches  []launchCall
	launchErr map[string]error // by name: an error => the BLOCKING LaunchSession returns it (non-survival)
	spawnErr  map[string]error // by name: an error => SpawnSession returns it (the tmux spawn failed)
	dies      map[string]bool  // by name: AwaitSurvival reports false (Claude collapsed in the settle window)
	alive     map[string]bool
	attached  map[string]bool // by name: a tmux client is attached (drives Manager.Status)
	// holder + reportOnLaunch model a started-session report ALREADY waiting in the holder by the
	// time the launch's fold runs (ordering ii, PATH 2c): a successful launch (either shape) Puts the
	// scripted report for the name into the shared holder, so the manager's holder.Read sees the
	// report, just as it would in production when the hook's ReportStarted beat the fold.
	holder         *ReportHolder
	reportOnLaunch map[string]Report
	// beforeLaunch, when set for a name, runs (under no manager lock from the launcher's view, but
	// WHILE the manager holds m.mu) at the START of a launch (either shape) — used by the
	// during-launch ordering test to fire a concurrent ReportStarted and prove it blocks on m.mu.
	beforeLaunch map[string]func()
	// awaitEntered / awaitRelease, when set, make AwaitSurvival announce that it has entered the poll
	// and then PARK until the test releases it — a settle window with a controllable duration and no
	// wall clock (see AwaitSurvival).
	awaitEntered chan string
	awaitRelease chan struct{}
}

type launchCall struct {
	name      string
	sessionID string
	cwd       string
	nudge     bool
}

func newFakeLauncher() *fakeLauncher {
	return &fakeLauncher{
		launchErr:      map[string]error{},
		spawnErr:       map[string]error{},
		dies:           map[string]bool{},
		alive:          map[string]bool{},
		reportOnLaunch: map[string]Report{},
		beforeLaunch:   map[string]func(){},
	}
}

func (f *fakeLauncher) LaunchSession(name, sessionID, cwd string, nudge bool) error {
	f.runBeforeLaunch(name)

	f.mu.Lock()
	defer f.mu.Unlock()
	f.launches = append(f.launches, launchCall{name, sessionID, cwd, nudge})
	if err := f.launchErr[name]; err != nil {
		return err
	}
	f.alive[name] = true
	f.putReport(name)
	return nil
}

// SpawnSession models the create path's optimistic spawn: it records the launch and returns as soon
// as the (fake) tmux session exists. A scripted spawnErr is the tmux SPAWN failing — nothing goes
// alive, so no row may be persisted. Whether the session then SURVIVES is decided independently by
// AwaitSurvival (dies), never here.
func (f *fakeLauncher) SpawnSession(name, cwd string) error {
	f.runBeforeLaunch(name)

	f.mu.Lock()
	defer f.mu.Unlock()
	f.launches = append(f.launches, launchCall{name, "", cwd, false})
	if err := f.spawnErr[name]; err != nil {
		return err
	}
	f.alive[name] = true
	f.putReport(name)
	return nil
}

// AwaitSurvival models the background watch's settle-window poll: a name scripted in dies collapses
// inside the window (so its tmux session drops out of the alive set, exactly as a dead session does,
// and the manager's reap sees it dead on the in-lock re-check); any other name reports its current
// liveness — true after a successful spawn.
//
// awaitEntered/awaitRelease model the DURATION of the real 3 s window without any wall clock: the poll
// announces itself on awaitEntered and then parks until the test closes awaitRelease. That is what lets
// the production-dispatch test prove Start returned WHILE the poll was still in flight. Both channels
// are read under f.mu but waited on OFF it, so a parked poll never blocks the launcher's other seams.
func (f *fakeLauncher) AwaitSurvival(name string) bool {
	f.mu.Lock()
	entered, release := f.awaitEntered, f.awaitRelease
	f.mu.Unlock()
	if entered != nil {
		entered <- name
	}
	if release != nil {
		<-release
	}

	f.mu.Lock()
	defer f.mu.Unlock()
	if f.dies[name] {
		delete(f.alive, name)
		return false
	}
	return f.alive[name]
}

// runBeforeLaunch fires the scripted at-the-start-of-the-launch hook (the manager holds m.mu here).
func (f *fakeLauncher) runBeforeLaunch(name string) {
	f.mu.Lock()
	hook := f.beforeLaunch[name]
	f.mu.Unlock()
	if hook != nil {
		hook()
	}
}

// putReport stages the scripted hook report for a just-launched name into the shared holder. Caller
// holds f.mu.
func (f *fakeLauncher) putReport(name string) {
	if r, ok := f.reportOnLaunch[name]; ok && f.holder != nil {
		f.holder.Put(name, r)
	}
}

func (f *fakeLauncher) TmuxAlive(name string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.alive[name]
}

// TmuxAttached reports whether the named session is in the scripted attached set (the daemon-side
// attach detection the manager's Status reads). Defaults to false for every name (no client attached)
// until a test seeds f.attached.
func (f *fakeLauncher) TmuxAttached(name string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.attached[name]
}

// setAttached seeds the scripted attached set for the manager Status attach-detection tests.
func (f *fakeLauncher) setAttached(name string, v bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.attached == nil {
		f.attached = map[string]bool{}
	}
	f.attached[name] = v
}

func (f *fakeLauncher) setAlive(name string, v bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.alive[name] = v
}

// isAlive reads the alive set under the launcher's lock (so the shared package-var seams below
// observe the same map the launcher's skip-if-alive read uses).
func (f *fakeLauncher) isAlive(name string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.alive[name]
}

// kill removes the EXACTLY-named session from the alive set under the launcher's lock
// (modelling `tmux kill-session -t =name`).
func (f *fakeLauncher) kill(name string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	delete(f.alive, name)
}

func (f *fakeLauncher) calls() []launchCall {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]launchCall, len(f.launches))
	copy(out, f.launches)
	return out
}

// newManagerProdDispatch wires a Manager over a t.TempDir() private state dir with a fake launcher, a
// shared report holder, a fixed now, and a recording kill seam, KEEPING NewManager's production
// dispatchWatch (a goroutine). cfg.WorkRoot is still a TempDir (used by cwd resolution); the registry
// resolves under the state-dir seam, NOT under WorkRoot.
//
// Exactly ONE test uses it — TestStartProductionDispatchIsAsync, which exists to pin the production
// default itself: the goroutine dispatch is the whole optimistic create path, so without a test that
// runs it, reverting it to a blocking call would leave the suite green. Every other test takes
// newManager below, whose synchronous dispatch is what makes the package deterministic.
func newManagerProdDispatch(t *testing.T, l *fakeLauncher) (*Manager, *config.Config, *[]string) {
	t.Helper()
	useStateDir(t, t.TempDir())
	cfg := &config.Config{WorkRoot: t.TempDir()}
	cfg.Env.Cwd = "proj"
	holder := NewReportHolder()
	l.holder = holder
	fixedNow := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	var kills []string
	m := NewManager(cfg, l, holder)
	m.now = func() time.Time { return fixedNow }
	m.kill = func(name string) error { kills = append(kills, name); l.setAlive(name, false); return nil }
	return m, cfg, &kills
}

// newManager is newManagerProdDispatch with the create path's survival watch pinned to run
// SYNCHRONOUSLY — inline in Start's caller, after Start released m.mu (dispatching under the lock
// would deadlock: the watch reaps through reapDead, which takes m.mu). That makes the package
// deterministic by construction: no test sleeps on a watch, and no watch goroutine outlives its test
// to race the next test's state dir. A test that needs to observe the pre-watch state (the optimistic
// row, before survival is known) overrides m.dispatchWatch itself to HOLD the closure and run it by
// hand.
func newManager(t *testing.T, l *fakeLauncher) (*Manager, *config.Config, *[]string) {
	t.Helper()
	m, cfg, kills := newManagerProdDispatch(t, l)
	m.dispatchWatch = func(watch func()) { watch() }
	return m, cfg, kills
}

// --- start primitive (TS-04-01, TS-06-04/05) ---

func TestStartLowestFreeAndRunning(t *testing.T) { // TS-01-01 (WK-01/WK-05/RE-03) + lowest-free
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)

	out, err := m.Start("", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	res := out.Result
	if res.Name != "claude" {
		t.Errorf("name = %q, want claude", res.Name)
	}
	if res.State != contracts.SessionStateRunning {
		t.Errorf("state = %q, want running", res.State)
	}
	state := ReadRegistry()
	if len(state.Sessions) != 1 || state.Sessions[0].Status != contracts.SessionRegistryStatusRunning {
		t.Fatalf("registry = %+v, want one running entry", state.Sessions)
	}
	// The fresh entry's lastActivityAt is seeded to the wall-clock now, never the zero instant.
	if state.Sessions[0].LastActivityAt.IsZero() {
		t.Errorf("lastActivityAt is the zero instant; want the seeded now")
	}
	// A cwd-less Start defaults to the env's absolute launch cwd (/work/<cwd>); the seeded row +
	// the launch target both carry that absolute path (seed-form == launch-target, RE-03).
	wantCwd := cfg.LaunchCwd()
	if state.Sessions[0].Cwd != wantCwd {
		t.Errorf("cwd = %q, want the absolute default %q", state.Sessions[0].Cwd, wantCwd)
	}
	calls := l.calls()
	if len(calls) != 1 || calls[0].cwd != wantCwd {
		t.Errorf("launch cwd = %+v, want the absolute default %q", calls, wantCwd)
	}
}

// CT-28: Start allocates its name over the CROSS-KIND union — a live headless reservation of "claude"
// on the shared authority makes the tmux Start take claude-2, never colliding across kinds.
func TestStartAllocatesOverHeadlessReservation(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	// Simulate a live headless session reserving "claude" on the manager's authority (as the engine's
	// Create does through the same shared instance in production).
	m.authority.Allocate(contracts.SessionModeHeadless)

	out, err := m.Start("", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if out.Result.Name != "claude-2" {
		t.Errorf("Start over a live headless claude = %q, want claude-2 (cross-kind union)", out.Result.Name)
	}
	// The tmux reservation is released after the row persists (the durable read then covers it), so a
	// later headless allocation reuses nothing stale — the authority now holds one headless (claude)
	// reservation plus the durable claude-2 row.
	if !m.authority.IsHeadless("claude") {
		t.Errorf("headless reservation for claude was lost")
	}
}

// TS-01-02 (WK-04/WK-03): Start(absolute) launches in and records that cwd VERBATIM (no join).
func TestStartChosenCwdVerbatim(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	out, err := m.Start("/work/DesignAssistant", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	res := out.Result
	if res.Name != "claude" {
		t.Errorf("name = %q, want claude", res.Name)
	}
	if got := ReadRegistry().Sessions[0].Cwd; got != "/work/DesignAssistant" {
		t.Errorf("recorded cwd = %q, want /work/DesignAssistant (verbatim)", got)
	}
	calls := l.calls()
	if len(calls) != 1 || calls[0].cwd != "/work/DesignAssistant" {
		t.Errorf("launch cwd = %+v, want /work/DesignAssistant (no WorkRoot join)", calls)
	}
}

// TS-01-03 (RE-06/WK-06): a cwd OUTSIDE /work is recorded + launched verbatim, never re-rooted.
func TestStartCwdOutsideWorkNotReRooted(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	if _, err := m.Start("/home/me", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if got := ReadRegistry().Sessions[0].Cwd; got != "/home/me" {
		t.Errorf("recorded cwd = %q, want /home/me (NOT re-rooted to /work/home/me)", got)
	}
	calls := l.calls()
	if len(calls) != 1 || calls[0].cwd != "/home/me" {
		t.Errorf("launch cwd = %+v, want /home/me (no WorkRoot join)", calls)
	}
}

// TS-01-04 (RE-02): /work itself is a valid cwd — recorded + launched as /work.
func TestStartCwdIsWorkRoot(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	if _, err := m.Start("/work", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if got := ReadRegistry().Sessions[0].Cwd; got != "/work" {
		t.Errorf("recorded cwd = %q, want /work", got)
	}
	calls := l.calls()
	if len(calls) != 1 || calls[0].cwd != "/work" {
		t.Errorf("launch cwd = %+v, want /work", calls)
	}
}

// TS-04-02 (ORDERING ii): a started-session report already waiting in the holder when the row is
// recorded folds into the freshly-persisted entry (PATH 2c — the only case 2c folds a non-empty
// report). On the optimistic create path the window for this is small (the fold now runs right after
// the spawn, not after the 3 s poll), which is why PATH 1b — asserted in manager_report_test.go — is
// the usual way a created row gets its id.
func TestStartFoldsReportWaitingInHolder(t *testing.T) { // TS-06-04
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	// The report is already waiting in the holder by the time the launch records the row (modeled by
	// the launcher Putting it during the spawn), so the manager's fold reads the new session's id back
	// via PATH 2c.
	l.reportOnLaunch["claude"] = Report{SessionId: "folded-id", LastActivityAt: "2026-06-19T13:00:00Z"}

	out, err := m.Start("", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	res := out.Result
	if res.SessionId != "folded-id" {
		t.Errorf("result sessionId = %q, want folded-id (report fold)", res.SessionId)
	}
	if got := ReadRegistry().Sessions[0].SessionId; got != "folded-id" {
		t.Errorf("registry sessionId = %q, want folded-id", got)
	}
}

// TS-04-04 (absent-report no-op): no report has arrived for the freshly launched name and the holder
// has no entry, so the entry keeps its seeded values (empty sessionId).
func TestStartNoReportYieldsDefinedEmptyId(t *testing.T) { // TS-06-05
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	out, err := m.Start("", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if out.Result.SessionId != "" {
		t.Errorf("result sessionId = %q, want \"\" (defined no-report-yet result)", out.Result.SessionId)
	}
}

// CT-12: the create failure that SURVIVES the optimistic rewrite — a failing tmux SPAWN. Start errors
// (the handler's 500) and persists nothing; there is no session to watch. (This test replaces the old
// TestStartNonSurvivalPersistsNothing: "persist only after survival" is exactly the invariant this
// slice inverts — non-survival on create is now a success plus a background reap, asserted below by
// TestStartOptimisticPersistsAndEmitsBeforeSurvival.)
func TestStartSpawnFailurePersistsNothing(t *testing.T) {
	l := newFakeLauncher()
	l.spawnErr["claude"] = fmt.Errorf("tmux new-session failed")
	m, _, _ := newManager(t, l)
	m.dispatchWatch = func(func()) { t.Error("a failed spawn must not dispatch a survival watch") }

	if _, err := m.Start("", "", "", false); err == nil {
		t.Fatalf("expected Start to error when the tmux spawn itself fails")
	}
	if got := ReadRegistry().Sessions; len(got) != 0 {
		t.Errorf("registry = %+v, want empty (no transient entry persisted)", got)
	}
}

// CT-09/CT-10/CT-13/CT-14 — the heart of the optimistic create path, and the inverse of the old
// "persist only after survival" invariant. Claude is scripted to COLLAPSE inside the settle window,
// and the watch is HELD (not run) so the test can observe the state at Start's return:
//
//   - Start returns SUCCESS with the row persisted and the open-session signal emitted, all BEFORE
//     survival is known (the watch has not run yet) — CT-09/CT-13.
//   - Running the watch then logs the death (one slog.Error naming the session) and reaps the row —
//     CT-10 — deterministically, with no sleep and no monitor tick — CT-14.
func TestStartOptimisticPersistsAndEmitsBeforeSurvival(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{""}}
	m.openSignaler = sig
	l.dies["claude"] = true // the fresh Claude collapses inside the launch-settle window
	var watch func()
	m.dispatchWatch = func(w func()) { watch = w } // hold it: Start must not depend on it

	out, err := m.Start("", "", "", false)
	if err != nil {
		t.Fatalf("Start must succeed on a spawned-then-dying Claude (optimistic create): %v", err)
	}
	if out.Result.Name != "claude" || out.Result.State != contracts.SessionStateRunning {
		t.Errorf("result = %+v, want claude / running", out.Result)
	}
	// The row is persisted and the signal emitted with survival still UNKNOWN.
	if got := ReadRegistry().Sessions; len(got) != 1 || got[0].Name != "claude" {
		t.Fatalf("registry = %+v, want the optimistically-persisted claude row (CT-09)", got)
	}
	if forwards := sig.snapshot(); len(forwards) != 1 || forwards[0].Name != "claude" {
		t.Fatalf("forwards = %+v, want one open-session signal emitted before survival (CT-09)", forwards)
	}
	if !out.Deliverable {
		t.Errorf("deliverable = false, want true (a subscriber was connected at emit time)")
	}
	if watch == nil {
		t.Fatal("Start dispatched no survival watch")
	}

	// Now the watch runs (in production: the goroutine finishing its poll ~3 s later).
	h := captureLogs(t)
	watch()
	errs := h.errors()
	if len(errs) != 1 {
		t.Fatalf("error log lines = %d %v, want exactly 1 (the death, CT-10)", len(errs), messages(errs))
	}
	if got := recordAttrs(errs[0])["name"]; got != "claude" {
		t.Errorf("death log name attr = %q, want claude", got)
	}
	if got := ReadRegistry().Sessions; len(got) != 0 {
		t.Errorf("registry = %+v, want empty (the watch reaps the dead row, CT-13)", got)
	}
}

// The happy create: Claude survives the settle window, so the watch is a pure no-op — the row it did
// NOT reap is still there and nothing is logged at ERROR.
func TestStartSurvivingLaunchWatchIsNoOp(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l) // the helper runs the watch synchronously inside Start
	h := captureLogs(t)

	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if got := ReadRegistry().Sessions; len(got) != 1 {
		t.Errorf("registry = %+v, want the surviving row kept (the watch must not reap it)", got)
	}
	if errs := h.errors(); len(errs) != 0 {
		t.Errorf("error log lines = %d %v, want none on a surviving create", len(errs), messages(errs))
	}
}

// The SIGTERM race, from the watch's side: the pod's flip lands between the optimistic persist and the
// watch's reap. The watch reaps only through reapDead, whose in-lock status re-read refuses a
// was-running row — so the row survives for the next boot's restore instead of being deleted by a
// background goroutine racing shutdown. (No new guard was added for this; the existing one covers it.)
// Nothing was reaped, so nothing is logged as a death either: the pod is shutting down, not collapsing.
func TestStartWatchNeverReapsWasRunningRow(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	l.dies["claude"] = true
	var watch func()
	m.dispatchWatch = func(w func()) { watch = w }

	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	// SIGTERM lands before the watch's poll returns.
	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	h := captureLogs(t)
	watch()

	state := ReadRegistry()
	if len(state.Sessions) != 1 || state.Sessions[0].Status != contracts.SessionRegistryStatusWasRunning {
		t.Errorf("registry = %+v, want the was-running row KEPT (the watch must never reap it)", state.Sessions)
	}
	if errs := h.errors(); len(errs) != 0 {
		t.Errorf("error log lines = %v, want none (a pod shutdown is not a launch death)", messages(errs))
	}
}

// A DELIBERATE teardown inside the settle window is not a death — and must not be logged as one. The
// survival poll bails the moment tmux reports the session gone and cannot tell a kill from a collapse,
// so the REAP is the arbiter: it removes the row only if that row is still the running row we launched
// and it is still dead. A stop (row already gone) and a clear (the name is live again under a fresh
// tmux session) therefore reap nothing and emit no ERROR — the worker console this slice is hardening
// must not carry a false "session died right after launch" for a user-requested stop.
func TestStartWatchNoDeathLogOnDeliberateTeardown(t *testing.T) {
	t.Run("stop inside the settle window", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		var watch func()
		m.dispatchWatch = func(w func()) { watch = w } // hold the watch: the teardown lands first

		if _, err := m.Start("", "", "", false); err != nil {
			t.Fatalf("Start: %v", err)
		}
		if err := m.Stop("claude"); err != nil { // kills tmux and removes the row
			t.Fatalf("Stop: %v", err)
		}
		h := captureLogs(t)
		watch() // the poll sees the session gone — because the STOP killed it

		if errs := h.errors(); len(errs) != 0 {
			t.Errorf("error log lines = %v, want none (a deliberate stop is not a launch death)", messages(errs))
		}
		if got := ReadRegistry().Sessions; len(got) != 0 {
			t.Errorf("registry = %+v, want empty (the stop already removed the row)", got)
		}
	})

	t.Run("clear inside the settle window", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		var watch func()
		m.dispatchWatch = func(w func()) { watch = w }

		if _, err := m.Start("", "", "", false); err != nil {
			t.Fatalf("Start: %v", err)
		}
		if _, err := m.Clear("claude"); err != nil { // kills and relaunches fresh in the same slot
			t.Fatalf("Clear: %v", err)
		}
		h := captureLogs(t)
		watch() // the name is live again (the relaunch) — no death, no reap

		if errs := h.errors(); len(errs) != 0 {
			t.Errorf("error log lines = %v, want none (a clear relaunch is not a launch death)", messages(errs))
		}
		if got := ReadRegistry().Sessions; len(got) != 1 {
			t.Errorf("registry = %+v, want the relaunched row kept (the watch must not reap it)", got)
		}
	})
}

// CT-09/CT-14 — the PRODUCTION dispatch default, and the ONLY test in the package that runs it: every
// other Manager here replaces dispatchWatch with the synchronous runner, so without this test the one
// line that makes create optimistic (NewManager's `go watch()`) would be exercised by nothing, and
// reverting it to a blocking call — restoring the ~3 s create this task exists to remove — would leave
// the whole suite green.
//
// The fake's survival poll PARKS until released, standing in for the settle window with no wall clock:
// Start must return with the poll still in flight (that IS the wait the create no longer pays).
// Releasing the poll then lets the watch see the death and reap, which the test awaits through the
// status-changed poke the sole registry writer fires on a successful persist — so nothing here sleeps.
func TestStartProductionDispatchIsAsync(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManagerProdDispatch(t, l) // keeps NewManager's dispatchWatch: go watch()
	l.dies["claude"] = true                 // the fresh Claude has collapsed — observable once the poll is released
	l.awaitEntered = make(chan string, 1)
	l.awaitRelease = make(chan struct{})
	persists := make(chan struct{}, 4)
	m.statusSignal = func() { persists <- struct{}{} } // write() fires this on every successful persist

	started := make(chan error, 1)
	go func() { _, err := m.Start("", "", "", false); started <- err }()

	// THE assertion: Start returns while the survival poll is still parked — the watch is off the
	// request path. A synchronous dispatch would park here until the timeout.
	select {
	case err := <-started:
		if err != nil {
			t.Fatalf("Start: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Start did not return while the survival poll was still in flight — the create path is " +
			"blocking on it; the production dispatch must run the watch in a goroutine (CT-09)")
	}
	// The watch really did run (it reached the poll), and the create really did persist its row.
	select {
	case name := <-l.awaitEntered:
		if name != "claude" {
			t.Fatalf("the watch polled %q, want claude", name)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the background watch never reached the survival poll")
	}
	<-persists // the optimistic create's own persist (it landed before Start returned)
	if got := ReadRegistry().Sessions; len(got) != 1 {
		t.Fatalf("registry = %+v, want the optimistically-persisted row while the poll is still running", got)
	}

	// Release the window: the watch observes the death and reaps the row on its own goroutine.
	close(l.awaitRelease)
	select {
	case <-persists:
	case <-time.After(2 * time.Second):
		t.Fatal("the background watch never reaped the dead row")
	}
	if got := ReadRegistry().Sessions; len(got) != 0 {
		t.Errorf("registry = %+v, want empty (the async watch reaped the dead row)", got)
	}
}

// --- clear primitive (TS-06-01/02/03) ---

func TestClearKillsAndRelaunchesFreshSameSlot(t *testing.T) { // TS-01-05 (V22) + TS-06-01/02
	l := newFakeLauncher()
	m, _, kills := newManager(t, l)
	// The row is recorded with a NON-DEFAULT absolute cwd (e.g. a folded mid-session cd). Clear
	// must relaunch in that SAME recorded cwd, NOT reset to env.cwd (V22).
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "old-id", Cwd: "/work/DesignAssistant", Status: contracts.SessionRegistryStatusRunning},
	}})
	// A STALE prior-session report sits in the holder; the relaunch's new SessionStart hook reports
	// a DISTINCT new-id (modeled by the launcher) carrying no cwd, so the seeded recorded cwd
	// survives the fold. The fold must yield new-id, proving the worker cleared the stale report
	// before relaunch and folded only the new session's id.
	l.holder.Put("claude", Report{SessionId: "old-id", LastActivityAt: "2026-06-19T13:00:00Z"})
	l.reportOnLaunch["claude"] = Report{SessionId: "new-id", LastActivityAt: "2026-06-19T14:00:00Z"}

	res, err := m.Clear("claude")
	if err != nil {
		t.Fatalf("Clear: %v", err)
	}
	if len(*kills) != 1 || (*kills)[0] != "claude" {
		t.Errorf("kills = %v, want [claude]", *kills)
	}
	if res.Name != "claude" || res.State != contracts.SessionStateRunning {
		t.Errorf("result = %+v, want name claude / running", res)
	}
	if res.SessionId != "new-id" {
		t.Errorf("result sessionId = %q, want new-id (relaunch + folded report)", res.SessionId)
	}
	// Relaunch was fresh (no prior id passed) and targeted the RECORDED cwd (V22 — the launch cd
	// target equals the recorded cwd, not env.cwd).
	calls := l.calls()
	if len(calls) != 1 || calls[0].name != "claude" || calls[0].sessionID != "" {
		t.Errorf("launch calls = %+v, want one fresh launch under claude", calls)
	}
	if calls[0].cwd != "/work/DesignAssistant" {
		t.Errorf("launch cwd = %q, want /work/DesignAssistant (Clear reuses the recorded cwd, V22)", calls[0].cwd)
	}
	state := ReadRegistry()
	if len(state.Sessions) != 1 || state.Sessions[0].SessionId != "new-id" || state.Sessions[0].Cwd != "/work/DesignAssistant" {
		t.Errorf("registry = %+v, want one fresh entry keeping the recorded cwd in the same slot (V22)", state.Sessions)
	}
}

// TS-04-04b (stale-prior-report guard, DISTINCT from the absent-report case): the holder still
// carries a PRIOR session's report when the name is relaunched fresh; Clear's holder.Clear before
// relaunch must drop it so the post-survival fold reads nothing — never the stale "old-id".
func TestClearStalePriorReportClearedBeforeRelaunch(t *testing.T) { // TS-06-05 (clear/reuse)
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "old-id", Cwd: "proj", Status: contracts.SessionRegistryStatusRunning},
	}})
	// Stage a STALE prior-session report but DO NOT script a new one: the new hook has not reported
	// within the survival poll, so the fold must read the (now-cleared) stale report as absent and
	// yield the defined empty id — never the stale "old-id".
	l.holder.Put("claude", Report{SessionId: "old-id", LastActivityAt: "2026-06-19T14:00:00Z"})

	res, err := m.Clear("claude")
	if err != nil {
		t.Fatalf("Clear: %v", err)
	}
	if res.SessionId != "" {
		t.Errorf("result sessionId = %q, want \"\" (stale report cleared before relaunch)", res.SessionId)
	}
	if got := ReadRegistry().Sessions[0].SessionId; got != "" {
		t.Errorf("registry sessionId = %q, want \"\" (no stale id persisted for next-boot --resume)", got)
	}
}

// newManagerRealKill wires a Manager that drives the PRODUCTION killTmuxSession (not the
// wholesale m.kill fake), so a Clear test exercises the real liveness-guard -> exact-match-kill
// sequencing. THREE seams share ONE alive-set map (the launcher's f.alive): the launcher's own
// TmuxAlive (skip-if-alive read), the package var session.TmuxSessionAlive (killTmuxSession's
// liveness guard), and the runTmux seam (the kill, exact-matched). All three exact-match the
// name, so the post-kill skip-if-alive read sees the kill's mutation coherently.
func newManagerRealKill(t *testing.T, l *fakeLauncher) (*Manager, *config.Config) {
	t.Helper()
	useStateDir(t, t.TempDir())
	cfg := &config.Config{WorkRoot: t.TempDir()}
	cfg.Env.Cwd = "proj"
	holder := NewReportHolder()
	l.holder = holder
	fixedNow := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	m := NewManager(cfg, l, holder)
	m.now = func() time.Time { return fixedNow }
	m.dispatchWatch = func(watch func()) { watch() } // synchronous, like newManager (see its comment)
	// kill is left as the production killTmuxSession (NewManager's default).

	origAlive := TmuxSessionAlive
	origRun := runTmux
	t.Cleanup(func() {
		TmuxSessionAlive = origAlive
		runTmux = origRun
	})
	// killTmuxSession's liveness guard reads this package var; point it at the shared map,
	// exact-matched (the fake map is keyed by exact name).
	TmuxSessionAlive = func(name string) bool { return l.isAlive(name) }
	// The kill mutates the shared map, exact-matched (kill-session -t =name removes only name).
	runTmux = func(args ...string) error {
		if len(args) == 3 && args[0] == "kill-session" && args[1] == "-t" && len(args[2]) > 0 && args[2][0] == '=' {
			l.kill(args[2][1:])
		}
		return nil
	}
	return m, cfg
}

// TS-02-01: Clear of a LIVE claude kills =claude then relaunches fresh (relaunch NOT skipped;
// new id in the same slot).
func TestClearLiveSessionKillsThenRelaunchesNewId(t *testing.T) { // WK-02
	l := newFakeLauncher()
	m, _ := newManagerRealKill(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "old-id", Cwd: "proj", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true) // a LIVE boot session
	l.holder.Put("claude", Report{SessionId: "old-id", LastActivityAt: "2026-06-19T13:00:00Z"})
	l.reportOnLaunch["claude"] = Report{SessionId: "new-id", LastActivityAt: "2026-06-19T14:00:00Z"}

	res, err := m.Clear("claude")
	if err != nil {
		t.Fatalf("Clear: %v", err)
	}
	// The real killTmuxSession ran and removed the live session, so LaunchSession's skip-if-alive
	// saw claude dead and a fresh launch fired (NOT a no-op).
	calls := l.calls()
	if len(calls) != 1 || calls[0].name != "claude" || calls[0].sessionID != "" {
		t.Fatalf("launch calls = %+v, want one fresh launch under claude (relaunch must NOT be skipped)", calls)
	}
	if res.SessionId != "new-id" {
		t.Errorf("result sessionId = %q, want new-id (fresh relaunch + folded report)", res.SessionId)
	}
	state := ReadRegistry()
	if len(state.Sessions) != 1 || state.Sessions[0].SessionId != "new-id" {
		t.Errorf("registry = %+v, want one fresh entry with the new id in the same slot", state.Sessions)
	}
}

// TS-02-02: Clear of claude with a coexisting LIVE claude-2 kills+relaunches only claude;
// claude-2 stays alive and is never killed or relaunched (no cross-match through Clear).
func TestClearDoesNotCrossMatchLiveSibling(t *testing.T) { // WK-02 (direction 1)
	l := newFakeLauncher()
	m, _ := newManagerRealKill(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "old-id", Cwd: "proj", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sib-id", Cwd: "proj", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)
	l.setAlive("claude-2", true)
	l.reportOnLaunch["claude"] = Report{SessionId: "new-id"}

	if _, err := m.Clear("claude"); err != nil {
		t.Fatalf("Clear: %v", err)
	}
	if !l.isAlive("claude-2") {
		t.Errorf("claude-2 must stay alive — Clear(claude) must not cross-match it")
	}
	for _, c := range l.calls() {
		if c.name == "claude-2" {
			t.Errorf("claude-2 was relaunched (%+v); Clear(claude) must never touch it", c)
		}
	}
}

// TS-02-03: Clear of claude when claude itself is NOT alive but a LIVE claude-2 exists — the
// kill is a no-op (claude absent), claude-2 is untouched, and a fresh claude launches (relaunch
// fires). Proves the absent-target kill does not match claude-2.
func TestClearAbsentTargetNoOpKillStillRelaunches(t *testing.T) { // WK-02 (direction 2)
	l := newFakeLauncher()
	m, _ := newManagerRealKill(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "old-id", Cwd: "proj", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sib-id", Cwd: "proj", Status: contracts.SessionRegistryStatusRunning},
	}})
	// claude is registered but NOT alive in tmux; claude-2 is alive.
	l.setAlive("claude-2", true)
	l.reportOnLaunch["claude"] = Report{SessionId: "new-id"}

	res, err := m.Clear("claude")
	if err != nil {
		t.Fatalf("Clear: %v", err)
	}
	if !l.isAlive("claude-2") {
		t.Errorf("claude-2 must stay alive — the absent-target kill must not match it")
	}
	// The relaunch still fires (claude was registered; the kill being a no-op does not block it).
	calls := l.calls()
	if len(calls) != 1 || calls[0].name != "claude" {
		t.Fatalf("launch calls = %+v, want one fresh claude launch", calls)
	}
	if res.SessionId != "new-id" {
		t.Errorf("result sessionId = %q, want new-id", res.SessionId)
	}
}

func TestClearUnknownNameIsUnknownSession(t *testing.T) { // TS-05-08 backing
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	_, err := m.Clear("nope")
	if !IsUnknownSession(err) {
		t.Errorf("Clear(unknown) err = %v, want unknown-session sentinel", err)
	}
}

// CT-11: Clear keeps the BLOCKING survival poll — it drives LaunchSession (whose error means "did not
// survive"), still fails on a non-surviving relaunch, and dispatches NO background watch. Only the
// create path is optimistic. (If Clear were rewired onto the optimistic spawn, launchErr would never
// fire and this test would see a nil error.)
func TestClearNonSurvivalErrors(t *testing.T) { // TS-05-09 backing
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	m.dispatchWatch = func(func()) { t.Error("Clear must not dispatch a survival watch — it blocks on the poll (CT-11)") }
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.launchErr["claude"] = fmt.Errorf("did not survive")
	if _, err := m.Clear("claude"); err == nil || IsUnknownSession(err) {
		t.Errorf("Clear non-survival err = %v, want a plain (non-404) error", err)
	}
}

// --- stop primitive (TS-05-05/06) ---

func TestStopRemovesAndIsIdempotent(t *testing.T) {
	l := newFakeLauncher()
	m, _, kills := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)

	if err := m.Stop("claude"); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	if len(ReadRegistry().Sessions) != 0 {
		t.Errorf("entry not removed")
	}
	if len(*kills) != 1 {
		t.Errorf("kills = %v, want one", *kills)
	}
	// Idempotent: stopping an unknown/already-stopped name is a no-op success.
	if err := m.Stop("claude"); err != nil {
		t.Errorf("idempotent Stop err = %v, want nil", err)
	}
	if err := m.Stop("never-existed"); err != nil {
		t.Errorf("Stop(unknown) err = %v, want nil", err)
	}
}

// --- restore-all (TS-03-01..06) ---

func TestRestoreEmptyStartsOneFreshClaude(t *testing.T) { // TS-03-05 + TS-01-06 (RE-03) + WK-02
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	// Opt into the autoStart gate so the empty-registry branch seeds the default claude (WK-02).
	cfg.Env.ClaudeCode = &contracts.WorkerClaudeCode{AutoStart: true}

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	wantCwd := cfg.LaunchCwd()
	calls := l.calls()
	if len(calls) != 1 || calls[0].name != "claude" || calls[0].sessionID != "" {
		t.Errorf("calls = %+v, want one fresh claude", calls)
	}
	if calls[0].cwd != wantCwd {
		t.Errorf("launch cwd = %q, want the absolute default %q", calls[0].cwd, wantCwd)
	}
	state := ReadRegistry()
	if len(state.Sessions) != 1 || state.Sessions[0].Name != "claude" ||
		state.Sessions[0].Status != contracts.SessionRegistryStatusRunning {
		t.Errorf("registry = %+v, want one running claude", state.Sessions)
	}
	// The empty-registry boot session is recorded with the absolute default cwd (RE-03), so the
	// TUI's absolute pwd in that directory matches the seeded row.
	if state.Sessions[0].Cwd != wantCwd {
		t.Errorf("seeded cwd = %q, want the absolute default %q (RE-03)", state.Sessions[0].Cwd, wantCwd)
	}
}

// WK-01: an empty registry with autoStart false (here nil ClaudeCode, the suppressed default)
// seeds NOTHING. RestoreAll still returns nil (so the always-enabled launch-claude step completes
// and /readyz reaches ready), no launcher call is made, and the registry stays empty.
func TestRestoreEmptyAutoStartFalseSeedsNothing(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	// The default fixture leaves cfg.Env.ClaudeCode nil, which the gate resolves to suppressed.

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	if calls := l.calls(); len(calls) != 0 {
		t.Errorf("calls = %+v, want none (autoStart false suppresses the seed, WK-01)", calls)
	}
	if state := ReadRegistry(); len(state.Sessions) != 0 {
		t.Errorf("registry = %+v, want empty (autoStart false seeds nothing, WK-01)", state.Sessions)
	}
}

// WK-03: a NON-empty registry is always fully restored regardless of autoStart — the gate is
// strictly inside the empty-registry branch, so leaving ClaudeCode nil (suppressed) does not
// suppress restoring already-tracked sessions.
func TestRestoreNonEmptyAutoStartFalseRestoresAll(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	// ClaudeCode left nil (autoStart false); the two tracked sessions must still be restored.
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/home/me", Status: contracts.SessionRegistryStatusWasRunning},
		{Name: "claude2", SessionId: "sess-2", Cwd: "/home/me/two", Status: contracts.SessionRegistryStatusWasRunning},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	calls := l.calls()
	if len(calls) != 2 {
		t.Fatalf("calls = %+v, want both tracked sessions restored (WK-03)", calls)
	}
	if calls[0].sessionID != "sess-1" || calls[1].sessionID != "sess-2" {
		t.Errorf("restored ids = %q,%q, want sess-1,sess-2 (WK-03)", calls[0].sessionID, calls[1].sessionID)
	}
	state := ReadRegistry()
	if len(state.Sessions) != 2 {
		t.Fatalf("registry = %+v, want both sessions retained (WK-03)", state.Sessions)
	}
	for _, s := range state.Sessions {
		if s.Status != contracts.SessionRegistryStatusRunning {
			t.Errorf("session %q status = %q, want running (forced on restore, WK-03)", s.Name, s.Status)
		}
	}
}

// TS-04-05 (WK-02/RE-06): a restored row launches in its recorded absolute cwd, and a report waiting
// in the holder (a mid-session cd) is folded over the seed so the row self-heals (a 2c instance).
func TestRestoreFoldsReportCwdSelfHeal(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/home/me", Status: contracts.SessionRegistryStatusWasRunning},
	}})
	// The boot hook reports a DEEPER cwd (a mid-session cd) into the holder by survival, folded verbatim.
	l.reportOnLaunch["claude"] = Report{SessionId: "sess-1", Cwd: "/home/me/sub", LastActivityAt: "2026-06-19T14:00:00Z"}

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	calls := l.calls()
	// The launch targeted the PRE-FOLD recorded cwd verbatim (no WorkRoot join for a non-/work cwd).
	if len(calls) != 1 || calls[0].cwd != "/home/me" {
		t.Fatalf("launch cwd = %+v, want /home/me (recorded value, RE-06)", calls)
	}
	// The row self-heals to the report's mid-session cd.
	if got := ReadRegistry().Sessions[0].Cwd; got != "/home/me/sub" {
		t.Errorf("recorded cwd = %q, want /home/me/sub (folded report cwd, WK-02)", got)
	}
}

func TestRestoreResumesWithId(t *testing.T) { // TS-03-01
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "proj", Status: contracts.SessionRegistryStatusWasRunning},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	calls := l.calls()
	if len(calls) != 1 || calls[0].sessionID != "sess-1" {
		t.Errorf("calls = %+v, want one resume of sess-1", calls)
	}
	// WK-03/WK-07: a legacy/stale RELATIVE recorded cwd (proj) is /work-joined when resolved on
	// restart through restoreOne -> resolveCwd, never cd-ed raw from the worker's process cwd (/).
	wantCwd := config.ResolveLaunchCwd(cfg.WorkRoot, "proj")
	if calls[0].cwd != wantCwd {
		t.Errorf("launch cwd = %q, want %q (relative recorded cwd /work-joined, WK-03/WK-07)", calls[0].cwd, wantCwd)
	}
	// was-running flipped to running on restore.
	if got := ReadRegistry().Sessions[0].Status; got != contracts.SessionRegistryStatusRunning {
		t.Errorf("status = %q, want running (forced on restore)", got)
	}
}

// TS-02-01 (WK-02, seam 2): Manager.resolveCwd joins a non-empty RELATIVE requested cwd onto
// WorkRoot exactly once, returns an absolute requested cwd verbatim (D081 normal path), and falls
// back to LaunchCwd() for the empty default branch (unchanged).
func TestResolveCwdNormalizesAtSeam(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l) // cfg.WorkRoot is a t.TempDir(); cfg.Env.Cwd = "proj"

	if got, want := m.resolveCwd("X"), config.ResolveLaunchCwd(cfg.WorkRoot, "X"); got != want {
		t.Errorf("resolveCwd(X) = %q, want %q (relative joins WorkRoot once)", got, want)
	}
	if got := m.resolveCwd("/home/me"); got != "/home/me" {
		t.Errorf("resolveCwd(/home/me) = %q, want /home/me verbatim (absolute, D081)", got)
	}
	if got, want := m.resolveCwd(""), cfg.LaunchCwd(); got != want {
		t.Errorf("resolveCwd(\"\") = %q, want LaunchCwd() %q (unchanged default branch)", got, want)
	}
}

func TestRestoreSkipsAliveSession(t *testing.T) { // TS-03-03
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	if len(l.calls()) != 0 {
		t.Errorf("calls = %+v, want 0 (skip-if-alive)", l.calls())
	}
}

func TestRestoreSequentialOrder(t *testing.T) { // TS-03-04
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "a", Status: contracts.SessionRegistryStatusWasRunning},
		{Name: "claude-2", SessionId: "b", Status: contracts.SessionRegistryStatusWasRunning},
		{Name: "claude-3", SessionId: "c", Status: contracts.SessionRegistryStatusWasRunning},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	calls := l.calls()
	want := []string{"claude", "claude-2", "claude-3"}
	if len(calls) != 3 {
		t.Fatalf("calls = %d, want 3", len(calls))
	}
	for i, c := range calls {
		if c.name != want[i] {
			t.Errorf("call %d = %q, want %q (registry order)", i, c.name, want[i])
		}
	}
}

func TestRestoreDeadIdFreshFallbackKeepsSlot(t *testing.T) { // TS-03-02
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude-2", SessionId: "dead", Cwd: "proj", Status: contracts.SessionRegistryStatusWasRunning},
	}})
	// LaunchSession (the production fallback) is a single call from the manager's view; the
	// fallback dance lives inside the Launcher. Here it simply succeeds, keeping the slot.
	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	state := ReadRegistry()
	if len(state.Sessions) != 1 || state.Sessions[0].Name != "claude-2" || state.Sessions[0].Cwd != "proj" {
		t.Errorf("registry = %+v, want claude-2 slot kept", state.Sessions)
	}
}

// CT-11 (restore leg): the boot restore keeps the BLOCKING poll too — it drives LaunchSession (which
// owns the resume->fresh fallback), raises loudly when the fresh launch does not survive, and
// dispatches no background watch.
func TestRestoreFreshFailureRaises(t *testing.T) { // TS-03-06
	l := newFakeLauncher()
	l.launchErr["claude"] = fmt.Errorf("did not survive")
	m, cfg, _ := newManager(t, l)
	m.dispatchWatch = func(func()) { t.Error("restore must not dispatch a survival watch — it blocks on the poll (CT-11)") }
	// Opt into the autoStart gate so the empty-registry branch attempts the fresh seed.
	cfg.Env.ClaudeCode = &contracts.WorkerClaudeCode{AutoStart: true}
	if err := m.RestoreAll(); err == nil {
		t.Errorf("RestoreAll should raise when a fresh launch fails (setup loud failure)")
	}
}

// --- status machine: SIGTERM flip + monitor (TS-04-02..06) ---

func TestFlipRunningToWasRunningPersists(t *testing.T) { // TS-04-02 (in isolation)
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", Status: contracts.SessionRegistryStatusRunning},
	}})

	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	for _, s := range ReadRegistry().Sessions {
		if s.Status != contracts.SessionRegistryStatusWasRunning {
			t.Errorf("entry %q status = %q, want was-running", s.Name, s.Status)
		}
	}
}

func TestMonitorRemovesEndedRunningEntry(t *testing.T) { // TS-04-03
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", false) // ended in tmux

	m.monitorTick()
	if len(ReadRegistry().Sessions) != 0 {
		t.Errorf("ended running entry should be removed")
	}
}

func TestMonitorKeepsEndedWasRunningEntry(t *testing.T) { // TS-04-04
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusWasRunning},
	}})
	l.setAlive("claude", false) // ended in tmux

	m.monitorTick()
	if len(ReadRegistry().Sessions) != 1 {
		t.Errorf("ended was-running entry must be KEPT for next-boot restore")
	}
}

func TestMonitorInLockReCheckGuardsWasRunning(t *testing.T) { // TS-04-05
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", false)

	// Simulate the SIGTERM flip landing AFTER the lock-free liveness sample but BEFORE the
	// in-lock status re-check-and-delete: reapDead re-reads the persisted status inside the
	// lock, sees was-running, and refuses to delete. We model "sampled running, then flipped"
	// by flipping the persisted status before calling reapDead directly (the lock-free sample
	// already happened and saw dead).
	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatal(err)
	}
	reaped, err := m.reapDead("claude")
	if err != nil {
		t.Fatalf("reapDead: %v", err)
	}
	if reaped {
		t.Errorf("reapDead reported a reap of a was-running entry; it must decline (and so report false)")
	}
	if len(ReadRegistry().Sessions) != 1 {
		t.Errorf("a was-running entry must NEVER be reaped (in-lock re-check is the guard)")
	}
}

func TestStateMachineRaceFree(t *testing.T) { // TS-04-06 (run under -race)
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)
	l.setAlive("claude-2", true)

	ctx, cancel := context.WithCancel(context.Background())
	var wg sync.WaitGroup
	wg.Add(4)

	// Monitor goroutine (production cadence; belt-and-braces).
	go func() {
		defer wg.Done()
		m.RunMonitor(ctx)
	}()
	// Reaper goroutine driving monitorTick() directly in a tight loop so the reaper's in-lock
	// check-and-delete genuinely races the flip + Start/Stop RMWs under -race (the production
	// MonitorInterval would not tick within the test window).
	go func() {
		defer wg.Done()
		for {
			select {
			case <-ctx.Done():
				return
			default:
				m.monitorTick()
			}
		}
	}()
	// Handler-style mutations.
	go func() {
		defer wg.Done()
		for i := 0; i < 50; i++ {
			m.List()
			_ = m.Stop("claude-2")
			_, _ = m.Start("", "", "", false)
		}
	}()
	// SIGTERM-style flip.
	go func() {
		defer wg.Done()
		for i := 0; i < 50; i++ {
			_ = m.FlipRunningToWasRunning()
		}
	}()

	time.Sleep(20 * time.Millisecond)
	cancel()
	wg.Wait()
}

// TS-05-01 (WK-06): a status=running entry sampled dead lock-free but ALIVE by the in-lock reap
// (a Clear/Start relaunch went live in the gap) survives — reapDead's in-lock TmuxAlive re-check
// sees it alive and skips the delete.
func TestReapDeadSkipsAliveSession(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	// The lock-free monitor sample saw it dead, but a relaunch went live before the reap: set it
	// alive so the IN-LOCK TmuxAlive re-check inside reapDead sees it alive and skips deletion.
	l.setAlive("claude", true)

	reaped, err := m.reapDead("claude")
	if err != nil {
		t.Fatalf("reapDead: %v", err)
	}
	// The declined reap is reported as such — that false is what tells watchLaunch a relaunch went live
	// under this name rather than the session dying (so it logs no death).
	if reaped {
		t.Errorf("reapDead reported a reap of a re-alive session; it must decline (and so report false)")
	}
	if len(ReadRegistry().Sessions) != 1 {
		t.Errorf("an alive session must survive reap (in-lock TmuxAlive re-check, WK-06)")
	}
}

// TS-05-02 (WK-07): an unclean-shutdown registry (status=running / no tmux) is NOT reaped by
// RunMonitor until RestoreAll opens the gate; after RestoreAll restores the entries alive, a
// subsequent tick does not reap the now-alive entries either.
func TestMonitorGatedUntilRestoreAll(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	// Unclean-shutdown state: status=running entries with NO live tmux. An ungated monitor tick would
	// reap these into an empty registry before restore could bring them back — the whole WK-07 hazard.
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning},
	}})

	// The gate is not open before RestoreAll, so RunMonitor parks on it and never reaps.
	select {
	case <-m.restoreGate:
		t.Fatal("restore gate open before RestoreAll ran — the monitor could reap not-yet-restored entries")
	default:
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go m.RunMonitor(ctx)

	// A parked monitor does nothing; the dead status=running entries survive the wait.
	time.Sleep(50 * time.Millisecond)
	if got := len(ReadRegistry().Sessions); got != 2 {
		t.Fatalf("registry = %d entries, want 2 (a gated monitor must not reap before RestoreAll, WK-07)", got)
	}

	// RestoreAll restores the entries (LaunchSession makes them alive) and opens the gate on success.
	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	select {
	case <-m.restoreGate:
	default:
		t.Fatal("restore gate not open after a successful RestoreAll (WK-07)")
	}

	// The restored entries are alive now; a subsequent tick (driven directly, deterministically) does
	// not reap them — the in-lock TmuxAlive re-check skips a live session.
	m.monitorTick()
	if got := len(ReadRegistry().Sessions); got != 2 {
		t.Errorf("registry = %d entries after restore+tick, want 2 (alive entries are not reaped)", got)
	}
}

// TS-05-03 (WK-07): RunMonitor blocked on the restore gate (RestoreAll never called) returns
// promptly when ctx is cancelled — the gate wait selects on ctx.Done(), so there is no goroutine
// leak at shutdown before the gate ever opens.
func TestMonitorGateCtxCancelUnblocks(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { m.RunMonitor(ctx); close(done) }()

	// RunMonitor is parked on the gate (RestoreAll never opened it); cancelling ctx must unblock it.
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("RunMonitor did not return on ctx cancel while gated (goroutine leak, WK-07)")
	}
}

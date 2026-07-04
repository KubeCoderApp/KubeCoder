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

// fakeLauncher is a scripted launcher: it records each LaunchSession call, returns the next
// scripted survival result (true unless LaunchErr scripts otherwise), and reports tmux
// liveness from the alive map.
type fakeLauncher struct {
	mu        sync.Mutex
	launches  []launchCall
	launchErr map[string]error // by name: an error => LaunchSession returns it (non-survival)
	alive     map[string]bool
	// holder + reportOnLaunch model a started-session report ALREADY waiting in the holder by the
	// time the launch's post-survival fold runs (ordering ii, PATH 2c): a successful LaunchSession
	// Puts the scripted report for the name into the shared holder, so the manager's post-survival
	// holder.Read sees the report, just as it would in production after a resumed session's boot
	// hook completed its ReportStarted before this name's launch reached survival.
	holder         *ReportHolder
	reportOnLaunch map[string]Report
	// beforeLaunch, when set for a name, runs (under no manager lock from the launcher's view, but
	// WHILE the manager holds m.mu) at the START of LaunchSession — used by the during-launch
	// ordering test to fire a concurrent ReportStarted and prove it blocks on m.mu.
	beforeLaunch map[string]func()
}

type launchCall struct {
	name      string
	sessionID string
	cwd       string
}

func newFakeLauncher() *fakeLauncher {
	return &fakeLauncher{
		launchErr:      map[string]error{},
		alive:          map[string]bool{},
		reportOnLaunch: map[string]Report{},
		beforeLaunch:   map[string]func(){},
	}
}

func (f *fakeLauncher) LaunchSession(name, sessionID, cwd string) error {
	f.mu.Lock()
	hook := f.beforeLaunch[name]
	f.mu.Unlock()
	if hook != nil {
		hook()
	}

	f.mu.Lock()
	defer f.mu.Unlock()
	f.launches = append(f.launches, launchCall{name, sessionID, cwd})
	if err := f.launchErr[name]; err != nil {
		return err
	}
	f.alive[name] = true
	if r, ok := f.reportOnLaunch[name]; ok && f.holder != nil {
		f.holder.Put(name, r)
	}
	return nil
}

func (f *fakeLauncher) TmuxAlive(name string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.alive[name]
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

// newManager wires a Manager over a t.TempDir() private state dir with a fake launcher, a shared
// report holder, a fixed now, and a recording kill seam. cfg.WorkRoot is still a TempDir (used by
// cwd resolution); the registry resolves under the state-dir seam, NOT under WorkRoot.
func newManager(t *testing.T, l *fakeLauncher) (*Manager, *config.Config, *[]string) {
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

// --- start primitive (TS-04-01, TS-06-04/05) ---

func TestStartLowestFreeAndRunning(t *testing.T) { // TS-01-01 (WK-01/WK-05/RE-03) + lowest-free
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)

	out, err := m.Start("", false)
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

// TS-01-02 (WK-04/WK-03): Start(absolute) launches in and records that cwd VERBATIM (no join).
func TestStartChosenCwdVerbatim(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	out, err := m.Start("/work/DesignAssistant", false)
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

	if _, err := m.Start("/home/me", false); err != nil {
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

	if _, err := m.Start("/work", false); err != nil {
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

// TS-04-02 (ORDERING ii): a started-session report waiting in the holder at survival folds into the
// freshly-persisted entry (PATH 2c — the only case 2c folds a non-empty report).
func TestStartFoldsReportWaitingInHolder(t *testing.T) { // TS-06-04
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	// The report is already waiting in the holder by the time the launch reaches survival (modeled
	// by the launcher Putting it during LaunchSession), so the manager's post-survival fold reads
	// the new session's id back via PATH 2c.
	l.reportOnLaunch["claude"] = Report{SessionId: "folded-id", LastActivityAt: "2026-06-19T13:00:00Z"}

	out, err := m.Start("", false)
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

	out, err := m.Start("", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if out.Result.SessionId != "" {
		t.Errorf("result sessionId = %q, want \"\" (defined no-report-yet result)", out.Result.SessionId)
	}
}

func TestStartNonSurvivalPersistsNothing(t *testing.T) { // m2: persist only after survival
	l := newFakeLauncher()
	l.launchErr["claude"] = fmt.Errorf("did not survive")
	m, _, _ := newManager(t, l)

	if _, err := m.Start("", false); err == nil {
		t.Fatalf("expected Start to error on non-survival")
	}
	if got := ReadRegistry().Sessions; len(got) != 0 {
		t.Errorf("registry = %+v, want empty (no transient entry persisted)", got)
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

func TestClearNonSurvivalErrors(t *testing.T) { // TS-05-09 backing
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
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

func TestRestoreFreshFailureRaises(t *testing.T) { // TS-03-06
	l := newFakeLauncher()
	l.launchErr["claude"] = fmt.Errorf("did not survive")
	m, cfg, _ := newManager(t, l)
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

func TestMonitorInLockReCheckGuardsWasRunning(t *testing.T) { // in-lock was-running re-check (M2 guard; pre-existing, not a slice-066 TS-04 scenario)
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
	if err := m.reapDead("claude"); err != nil {
		t.Fatalf("reapDead: %v", err)
	}
	if len(ReadRegistry().Sessions) != 1 {
		t.Errorf("a was-running entry must NEVER be reaped (in-lock re-check is the guard)")
	}
}

// restoreDoneClosed reports whether m.restoreDone has been closed, via a non-blocking receive.
func restoreDoneClosed(m *Manager) bool {
	select {
	case <-m.restoreDone:
		return true
	default:
		return false
	}
}

// TS-04-01 (WK-06): reapDead's NEW in-lock TmuxAlive re-check skips a session that is alive again
// in tmux — even though the status-only check alone (still `running`, no SIGTERM flip) would have
// allowed the delete. Models a Clear/Start relaunch that went live between monitorTick's lock-free
// dead-sample and this reap.
func TestReapDeadSkipsSessionAliveAgainInLock(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true) // alive again by the time reapDead's critical section runs

	if err := m.reapDead("claude"); err != nil {
		t.Fatalf("reapDead: %v", err)
	}
	if len(ReadRegistry().Sessions) != 1 {
		t.Errorf("a session alive again in tmux must NEVER be reaped (in-lock liveness re-check, WK-06)")
	}
}

// TS-04-02 (WK-07): RestoreAll signals restoreDone on a SUCCESSFUL completion — in all three
// shapes: the empty-registry seed-nothing branch, the empty-registry seed-one-fresh-session
// branch, and the non-empty per-entry restore loop.
func TestRestoreAllSignalsRestoreDoneOnSuccessOnly(t *testing.T) {
	t.Run("empty registry, autoStart false (seeds nothing)", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)

		if err := m.RestoreAll(); err != nil {
			t.Fatalf("RestoreAll: %v", err)
		}
		if !restoreDoneClosed(m) {
			t.Errorf("restoreDone not signaled after a successful empty/seed-nothing RestoreAll")
		}
	})

	t.Run("empty registry, autoStart true (seeds one fresh session)", func(t *testing.T) {
		l := newFakeLauncher()
		m, cfg, _ := newManager(t, l)
		cfg.Env.ClaudeCode = &contracts.WorkerClaudeCode{AutoStart: true}

		if err := m.RestoreAll(); err != nil {
			t.Fatalf("RestoreAll: %v", err)
		}
		if !restoreDoneClosed(m) {
			t.Errorf("restoreDone not signaled after a successful empty/seed-one RestoreAll")
		}
	})

	t.Run("non-empty registry", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
			{Name: "claude", SessionId: "a", Status: contracts.SessionRegistryStatusWasRunning},
		}})

		if err := m.RestoreAll(); err != nil {
			t.Fatalf("RestoreAll: %v", err)
		}
		if !restoreDoneClosed(m) {
			t.Errorf("restoreDone not signaled after a successful non-empty RestoreAll")
		}
	})
}

// TS-04-03 (WK-07): a failing RestoreAll never signals restoreDone — the gate stays closed.
func TestRestoreAllDoesNotSignalOnFailure(t *testing.T) {
	l := newFakeLauncher()
	l.launchErr["claude"] = fmt.Errorf("did not survive")
	m, cfg, _ := newManager(t, l)
	cfg.Env.ClaudeCode = &contracts.WorkerClaudeCode{AutoStart: true}

	if err := m.RestoreAll(); err == nil {
		t.Fatal("RestoreAll should have failed (a non-surviving fresh launch)")
	}
	if restoreDoneClosed(m) {
		t.Errorf("restoreDone must stay unsignaled after a failing RestoreAll (WK-07)")
	}
}

// TS-04-04 (WK-07): RunMonitor started before RestoreAll ever ran returns promptly on ctx.Done()
// via its escape hatch — it does not deadlock waiting on the gate forever.
func TestRunMonitorReturnsOnCtxDoneWhileGated(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	// RestoreAll is never called — m.restoreDone stays unsignaled.

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		m.RunMonitor(ctx)
		close(done)
	}()

	time.Sleep(20 * time.Millisecond)
	cancel()

	select {
	case <-done:
	case <-time.After(1 * time.Second):
		t.Fatal("RunMonitor did not return on ctx.Done() while gated (deadlock)")
	}
}

// TS-04-05/06 (WK-07/WK-06, end-to-end): an unclean-shutdown registry (status=running, no tmux,
// autoStart false) survives a fast-ticking RunMonitor BEFORE RestoreAll runs (the gate blocks
// every tick), and still survives once RestoreAll has resumed it and the fast-ticking monitor is
// given another window (now protected by the liveness re-check, since it is alive post-restore).
func TestReaperGatedUntilRestoreCompletesThenSurvives(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	m.tickInterval = time.Millisecond // fast enough to tick many times within the test window if ungated
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", false) // unclean shutdown: no tmux, but still registered as running

	ctx, cancel := context.WithCancel(context.Background())
	monitorDone := make(chan struct{})
	go func() {
		m.RunMonitor(ctx)
		close(monitorDone)
	}()

	// TS-04-05: the gate blocks every tick until restore completes.
	time.Sleep(50 * time.Millisecond)
	if len(ReadRegistry().Sessions) != 1 {
		t.Fatalf("registry entry reaped before RestoreAll ran (the restore-completion gate did not hold)")
	}

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}

	// TS-04-06: post-restore the entry is alive again — it survives the still-fast-ticking monitor.
	time.Sleep(50 * time.Millisecond)
	if len(ReadRegistry().Sessions) != 1 {
		t.Fatalf("registry entry reaped after restore (liveness re-check did not protect it)")
	}

	// Stop the monitor goroutine and wait for it to fully exit before returning, so it never
	// races the NEXT test's useStateDir/SetStateDir against this test's shared package state.
	cancel()
	select {
	case <-monitorDone:
	case <-time.After(2 * time.Second):
		t.Fatal("RunMonitor did not return after cancel")
	}
}

func TestStateMachineRaceFree(t *testing.T) { // state-machine race-freedom, run under -race (pre-existing, not a slice-066 TS-04 scenario)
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
			_, _ = m.Start("", false)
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

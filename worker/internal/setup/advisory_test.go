package setup

import (
	"bytes"
	"context"
	"io"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/notify"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstatus"
)

// hasHomeOverride reports whether env carries a HOME=<home> override (relocated from the
// deleted hooks_test.go for the advisory HOME-override assertion).
func hasHomeOverride(env []string, home string) bool {
	want := "HOME=" + home
	for _, kv := range env {
		if kv == want {
			return true
		}
	}
	return false
}

// stepByName indexes a SetupStatus's steps by name.
func stepByName(s *contracts.SetupStatus) map[string]contracts.SetupStep {
	out := map[string]contracts.SetupStep{}
	if s == nil {
		return out
	}
	for _, step := range s.Steps {
		out[step.Name] = step
	}
	return out
}

// setupOpts builds SettingsOpts under a fresh temp WorkRoot with the given packages and setup
// commands (the launch cwd is materialised by the caller when a setup command must run).
func setupOpts(t *testing.T, packages, setup []string) internaltest.SettingsOpts {
	t.Helper()
	return internaltest.SettingsOpts{WorkRoot: t.TempDir(), Packages: packages, Setup: setup}
}

func TestAdvisoryRunOrder(t *testing.T) { // TS-01-01, TS-01-02
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, []string{"make build"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	rec := &recordingRunner{}
	RunAdvisorySetup(context.Background(), cfg, rec, setupstatus.New(), internaltest.NewFakeNotifier(), io.Discard)

	got := rec.lines()
	want := []string{
		"sudo /usr/bin/apt-get update",
		"sudo /usr/bin/apt-get install -y curl",
		"make build",
	}
	if len(got) != len(want) {
		t.Fatalf("invocations = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Errorf("invocation %d = %q, want %q", i, got[i], want[i])
		}
	}

	// apt-get update exactly once.
	count := 0
	for _, l := range got {
		if strings.Contains(l, "apt-get update") {
			count++
		}
	}
	if count != 1 {
		t.Errorf("apt-get update invoked %d times, want exactly 1", count)
	}
}

func TestAdvisoryEmptyPackagesSkipsInstall(t *testing.T) { // TS-01-03
	cfg := internaltest.MakeConfig(setupOpts(t, nil, []string{"echo hi"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	rec := &recordingRunner{}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), io.Discard)

	for _, l := range rec.lines() {
		if strings.Contains(l, "apt-get install") {
			t.Fatalf("apt-get install should NOT be invoked when packages empty; got %v", rec.lines())
		}
	}
	steps := stepByName(holder.Snapshot())
	if steps["apt-install"].Status != contracts.SetupStepStatusSkipped {
		t.Errorf("apt-install status = %q, want skipped", steps["apt-install"].Status)
	}
	if steps["apt-install"].Command != "apt-get install -y" {
		t.Errorf("apt-install command = %q, want 'apt-get install -y'", steps["apt-install"].Command)
	}
}

func TestAdvisoryInstallCommandLogicalForm(t *testing.T) { // TS-01-04
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"openjdk-8-jdk", "curl"}, nil))
	rec := &recordingRunner{}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), io.Discard)

	// apt-get install invoked once with package names as argv elements.
	var installSpec, found = func() (specArgs []string, ok bool) {
		for _, s := range rec.specs {
			if len(s.Args) >= 4 && s.Args[1] == "/usr/bin/apt-get" && s.Args[2] == "install" {
				return s.Args, true
			}
		}
		return nil, false
	}()
	if !found {
		t.Fatalf("no apt-get install invocation recorded: %v", rec.lines())
	}
	wantArgs := []string{"sudo", "/usr/bin/apt-get", "install", "-y", "openjdk-8-jdk", "curl"}
	if len(installSpec) != len(wantArgs) {
		t.Fatalf("install argv = %v, want %v", installSpec, wantArgs)
	}
	for i := range wantArgs {
		if installSpec[i] != wantArgs[i] {
			t.Errorf("install argv[%d] = %q, want %q", i, installSpec[i], wantArgs[i])
		}
	}

	steps := stepByName(holder.Snapshot())
	if steps["apt-install"].Command != "apt-get install -y openjdk-8-jdk curl" {
		t.Errorf("apt-install command = %q, want logical 'apt-get install -y openjdk-8-jdk curl'", steps["apt-install"].Command)
	}
}

func TestAdvisoryElevationAndShellModes(t *testing.T) { // TS-01-05, WK-05
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, []string{"make build"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	rec := &recordingRunner{}
	RunAdvisorySetup(context.Background(), cfg, rec, setupstatus.New(), internaltest.NewFakeNotifier(), io.Discard)

	// apt specs: non-shell argv beginning sudo /usr/bin/apt-get.
	for _, s := range rec.specs[:2] {
		if s.Shell {
			t.Errorf("apt spec should be non-shell argv: %v", s)
		}
		if len(s.Args) < 2 || s.Args[0] != "sudo" || s.Args[1] != "/usr/bin/apt-get" {
			t.Errorf("apt spec argv = %v, want to begin sudo /usr/bin/apt-get", s.Args)
		}
	}

	// setup spec: shell mode, launch cwd, HOME-overridden env.
	setupSpec := rec.specs[2]
	if !setupSpec.Shell {
		t.Errorf("setup spec should be shell mode: %v", setupSpec)
	}
	if setupSpec.Cwd != cfg.LaunchCwd() {
		t.Errorf("setup spec cwd = %q, want %q", setupSpec.Cwd, cfg.LaunchCwd())
	}
	if setupSpec.Args[0] != "make build" {
		t.Errorf("setup spec cmd = %q, want 'make build'", setupSpec.Args[0])
	}
	if !hasHomeOverride(setupSpec.Env, cfg.Home) {
		t.Errorf("setup spec env missing HOME=%s override: %v", cfg.Home, setupSpec.Env)
	}
}

func TestAdvisoryContinuesThroughAptUpdateFailure(t *testing.T) { // TS-01-06
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, []string{"make build"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	// Fail call 0 (apt-update); the rest succeed.
	rec := &recordingRunner{failAt: map[int]bool{0: true}, outputs: []string{"update boom"}}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), io.Discard)

	// apt-install AND the setup command still ran (continue-through).
	if len(rec.specs) != 3 {
		t.Fatalf("invocations = %d (%v), want 3 (continue-through)", len(rec.specs), rec.lines())
	}
	snap := holder.Snapshot()
	steps := stepByName(snap)
	if steps["apt-update"].Status != contracts.SetupStepStatusFailed {
		t.Errorf("apt-update status = %q, want failed", steps["apt-update"].Status)
	}
	if steps["apt-update"].OutputTail != "update boom" {
		t.Errorf("apt-update tail = %q, want 'update boom'", steps["apt-update"].OutputTail)
	}
	if steps["apt-install"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("apt-install status = %q, want succeeded", steps["apt-install"].Status)
	}
	if steps["setup-1"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("setup-1 status = %q, want succeeded", steps["setup-1"].Status)
	}
	if snap.Overall != contracts.SetupStepStatusFailed {
		t.Errorf("overall = %q, want failed", snap.Overall)
	}
}

func TestAdvisoryContinuesThroughSetupFailure(t *testing.T) { // TS-01-07
	cfg := internaltest.MakeConfig(setupOpts(t, nil, []string{"make broken", "make ok"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	// Calls: 0=apt-update (ok), 1=setup-1 (fail, apt-install is skipped → no call), 2=setup-2 (ok)
	rec := &recordingRunner{failAt: map[int]bool{1: true}, outputs: []string{"", "setup1 boom", ""}}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), io.Discard)

	snap := holder.Snapshot()
	steps := stepByName(snap)
	if steps["setup-1"].Status != contracts.SetupStepStatusFailed {
		t.Errorf("setup-1 status = %q, want failed", steps["setup-1"].Status)
	}
	if steps["setup-1"].OutputTail != "setup1 boom" {
		t.Errorf("setup-1 tail = %q, want 'setup1 boom'", steps["setup-1"].OutputTail)
	}
	if steps["setup-2"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("setup-2 status = %q, want succeeded (continue-through)", steps["setup-2"].Status)
	}
	if snap.Overall != contracts.SetupStepStatusFailed {
		t.Errorf("overall = %q, want failed", snap.Overall)
	}
}

func TestAdvisoryAllSucceededOverall(t *testing.T) { // TS-01-08
	// Empty packages → apt-install skipped; apt-update + one setup succeed.
	cfg := internaltest.MakeConfig(setupOpts(t, nil, []string{"make build"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	rec := &recordingRunner{}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), io.Discard)

	snap := holder.Snapshot()
	if snap.Overall != contracts.SetupStepStatusSucceeded {
		t.Errorf("overall = %q, want succeeded (all succeeded/skipped)", snap.Overall)
	}
	steps := stepByName(snap)
	if steps["apt-update"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("apt-update status = %q, want succeeded", steps["apt-update"].Status)
	}
	if steps["apt-install"].Status != contracts.SetupStepStatusSkipped {
		t.Errorf("apt-install status = %q, want skipped", steps["apt-install"].Status)
	}
	if steps["setup-1"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("setup-1 status = %q, want succeeded", steps["setup-1"].Status)
	}
}

func TestAdvisoryOutputTailTruncationAndEmpty(t *testing.T) { // TS-01-09
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, nil)) // apt-update + apt-install
	big := strings.Repeat("A", 5000) + "TAIL_END"
	// call 0 = apt-update (oversize output), call 1 = apt-install (empty output)
	rec := &recordingRunner{outputs: []string{big, ""}}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), io.Discard)

	steps := stepByName(holder.Snapshot())
	updTail := steps["apt-update"].OutputTail
	if len(updTail) != outputTailLimit {
		t.Errorf("apt-update tail len = %d, want %d", len(updTail), outputTailLimit)
	}
	if updTail != big[len(big)-outputTailLimit:] {
		t.Errorf("apt-update tail is not the last %d bytes", outputTailLimit)
	}
	if !strings.HasSuffix(updTail, "TAIL_END") {
		t.Errorf("apt-update tail should retain the end of the output")
	}
	// Empty output → omitempty drops the tail; the succeeded step still recorded.
	if steps["apt-install"].OutputTail != "" {
		t.Errorf("apt-install tail = %q, want empty", steps["apt-install"].OutputTail)
	}
	if steps["apt-install"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("apt-install status = %q, want succeeded (tail captured for succeeded too)", steps["apt-install"].Status)
	}
}

func TestAdvisoryRunsEveryStart(t *testing.T) { // TS-01-10, WK-03
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, []string{"make build"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	rec := &recordingRunner{}
	RunAdvisorySetup(context.Background(), cfg, rec, setupstatus.New(), internaltest.NewFakeNotifier(), io.Discard)
	RunAdvisorySetup(context.Background(), cfg, rec, setupstatus.New(), internaltest.NewFakeNotifier(), io.Discard)

	// Each run does apt-update + apt-install + setup-1 = 3 invocations → 6 total.
	if len(rec.specs) != 6 {
		t.Fatalf("invocations = %d, want 6 (two full runs, no run-once gate)", len(rec.specs))
	}
	updates := 0
	for _, l := range rec.lines() {
		if strings.Contains(l, "apt-get update") {
			updates++
		}
	}
	if updates != 2 {
		t.Errorf("apt-get update invoked %d times across two runs, want 2", updates)
	}
}

func TestAdvisoryMissingCwdIsAdvisory(t *testing.T) { // TS-01-11
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		Setup:    []string{"make build", "make test"},
	})
	cfg.Env.Cwd = "does-not-exist"
	rec := &recordingRunner{}
	holder := setupstatus.New()

	// Must not panic.
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), io.Discard)

	// apt-update still ran (does not use the launch cwd); setup commands were NOT invoked.
	for _, l := range rec.lines() {
		if strings.Contains(l, "make ") {
			t.Errorf("setup command should not be invoked with a missing cwd; got %v", rec.lines())
		}
	}
	hasUpdate := false
	for _, l := range rec.lines() {
		if strings.Contains(l, "apt-get update") {
			hasUpdate = true
		}
	}
	if !hasUpdate {
		t.Errorf("apt-update should still run even with a missing launch cwd")
	}

	snap := holder.Snapshot()
	steps := stepByName(snap)
	for _, name := range []string{"setup-1", "setup-2"} {
		if steps[name].Status != contracts.SetupStepStatusFailed {
			t.Errorf("%s status = %q, want failed (cwd-missing advisory)", name, steps[name].Status)
		}
		if !strings.Contains(steps[name].OutputTail, "does not exist") {
			t.Errorf("%s tail = %q, want a cwd-missing message", name, steps[name].OutputTail)
		}
	}
	if snap.Overall != contracts.SetupStepStatusFailed {
		t.Errorf("overall = %q, want failed", snap.Overall)
	}
}

func TestAdvisoryInProgressObservable(t *testing.T) { // TS-01-12
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, nil))
	holder := setupstatus.New()

	// A runner that snapshots the holder DURING the apt-update call captures the running state.
	var midRun *contracts.SetupStatus
	rec := &snapshotDuringRunner{holder: holder, snapAtCall: 0, dest: &midRun}
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), io.Discard)

	if midRun == nil {
		t.Fatal("expected a mid-run snapshot")
	}
	if midRun.Overall != contracts.SetupStepStatusRunning {
		t.Errorf("mid-run overall = %q, want running", midRun.Overall)
	}
	mid := stepByName(midRun)
	if mid["apt-update"].Status != contracts.SetupStepStatusRunning {
		t.Errorf("mid-run apt-update status = %q, want running", mid["apt-update"].Status)
	}

	// The final snapshot has computed per-step outcomes.
	final := holder.Snapshot()
	if final.Overall != contracts.SetupStepStatusSucceeded {
		t.Errorf("final overall = %q, want succeeded", final.Overall)
	}
	if stepByName(final)["apt-update"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("final apt-update status not succeeded")
	}
}

func TestAdvisoryHonoursCancelledContext(t *testing.T) {
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, []string{"make build"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel() // already cancelled before the sequence starts
	rec := &recordingRunner{}
	RunAdvisorySetup(ctx, cfg, rec, setupstatus.New(), internaltest.NewFakeNotifier(), io.Discard)

	if len(rec.specs) != 0 {
		t.Errorf("cancelled ctx should launch no subprocesses; got %v", rec.lines())
	}
}

func TestAdvisoryReturnedOutputDrivesTail(t *testing.T) { // TS-06-03
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, nil))
	rec := &recordingRunner{outputs: []string{"update-output", "install-output"}}
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), io.Discard)

	steps := stepByName(holder.Snapshot())
	if steps["apt-update"].OutputTail != "update-output" {
		t.Errorf("apt-update tail = %q, want 'update-output' (driven by the fake)", steps["apt-update"].OutputTail)
	}
	if steps["apt-install"].OutputTail != "install-output" {
		t.Errorf("apt-install tail = %q, want 'install-output'", steps["apt-install"].OutputTail)
	}
}

// snapshotDuringRunner snapshots the holder while serving the call at snapAtCall (capturing the
// in-progress state the sequence published before invoking the runner), then succeeds.
type snapshotDuringRunner struct {
	holder     *setupstatus.Holder
	snapAtCall int
	dest       **contracts.SetupStatus
	calls      int
}

func (r *snapshotDuringRunner) Run(spec wexec.Spec) (string, error) {
	if r.calls == r.snapAtCall {
		*r.dest = r.holder.Snapshot()
	}
	r.calls++
	return "", nil
}

func TestAdvisoryForwardsEnvChangedOnEveryTransition(t *testing.T) { // WK-01
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, []string{"make build"}))
	cfg.Env.Cwd = "proj"
	// Pin a distinctive env id independently of the factory default so the EnvId assertion
	// proves the poke carries *this* env's id (and would fail loudly if the field were empty),
	// rather than passing trivially against whatever the factory hard-codes.
	const wantEnvId = "env-031-poke"
	cfg.Env.EnvId = wantEnvId
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}

	// The forward count IS the publish count by construction (Replace-then-Forward inside
	// publish()), so we assert it matches the known publish sequence. Derive the expected total
	// from named per-category terms (mirroring the runStep running+outcome pairing) so a change
	// to the publish sequence updates a self-documenting expression, not a magic number:
	//   initial(1) + 3 runStep steps × (running + outcome) + terminal(1).
	rec := &recordingRunner{}
	notifier := internaltest.NewFakeNotifier()
	holder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, rec, holder, notifier, io.Discard)

	forwards := notifier.ForwardsSnapshot()
	const (
		initialForwards  = 1 // initial snapshot publish
		runStepSteps     = 3 // apt-update, apt-install, setup-1
		forwardsPerStep  = 2 // running + outcome
		terminalForwards = 1 // terminal publish
	)
	wantForwards := initialForwards + runStepSteps*forwardsPerStep + terminalForwards
	if len(forwards) != wantForwards {
		t.Fatalf("forwards = %d, want %d (one poke per publish)", len(forwards), wantForwards)
	}

	for i, f := range forwards {
		if f.EnvId != wantEnvId {
			t.Errorf("forward[%d] EnvId = %q, want %q", i, f.EnvId, wantEnvId)
		}
		if f.Kind != contracts.NotificationKindEnvChanged {
			t.Errorf("forward[%d] Kind = %q, want %q", i, f.Kind, contracts.NotificationKindEnvChanged)
		}
		if f.Message != nil {
			t.Errorf("forward[%d] Message = %v, want nil", i, *f.Message)
		}
		if f.SessionName != nil {
			t.Errorf("forward[%d] SessionName = %v, want nil", i, *f.SessionName)
		}
	}

	// The terminal poke pairs with the terminal overall: the holder's final state is succeeded.
	if holder.Snapshot().Overall != contracts.SetupStepStatusSucceeded {
		t.Errorf("terminal overall = %q, want succeeded", holder.Snapshot().Overall)
	}
}

func TestAdvisoryForwardCountEqualsPublishCount(t *testing.T) { // WK-01
	// A skip transition and the missing-cwd recordFailed transition exercise the non-runStep
	// publish paths: empty packages → apt-install skip (1 publish), and a missing cwd →
	// recordFailed per setup command (1 publish each). Derive the expected total from named
	// per-category terms (not a magic number) so a change to this publish sequence updates a
	// self-documenting expression. Publishes here:
	//   initial(1) + apt-update runStep(running+outcome=2) + apt-install skip(1)
	//   + setup-1 recordFailed(1) + setup-2 recordFailed(1) + terminal(1).
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		Setup:    []string{"make build", "make test"},
	})
	cfg.Env.Cwd = "does-not-exist"
	rec := &recordingRunner{}
	notifier := internaltest.NewFakeNotifier()
	RunAdvisorySetup(context.Background(), cfg, rec, setupstatus.New(), notifier, io.Discard)

	forwards := notifier.ForwardsSnapshot()
	const (
		initialForwards    = 1 // initial snapshot publish
		aptUpdateForwards  = 2 // apt-update runStep: running + outcome
		aptInstallSkip     = 1 // empty packages → apt-install skip publish
		recordFailedSetups = 2 // setup-1 + setup-2 recordFailed (missing cwd), 1 each
		terminalForwards   = 1 // terminal publish
	)
	wantForwards := initialForwards + aptUpdateForwards + aptInstallSkip + recordFailedSetups + terminalForwards
	if len(forwards) != wantForwards {
		t.Fatalf("forwards = %d, want %d (one poke per publish incl. skip + recordFailed)", len(forwards), wantForwards)
	}
	for i, f := range forwards {
		if f.EnvId != cfg.Env.EnvId {
			t.Errorf("forward[%d] EnvId = %q, want %q", i, f.EnvId, cfg.Env.EnvId)
		}
		if f.Kind != contracts.NotificationKindEnvChanged {
			t.Errorf("forward[%d] Kind = %q, want %q", i, f.Kind, contracts.NotificationKindEnvChanged)
		}
		if f.Message != nil || f.SessionName != nil {
			t.Errorf("forward[%d] carries payload (message=%v sessionName=%v), want none", i, f.Message, f.SessionName)
		}
	}
}

func TestAdvisoryForwardIsBestEffortWithNoSubscriber(t *testing.T) { // WK-01
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, []string{"make build"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}

	// Baseline run against a recording notifier to capture the terminal overall.
	recNotifier := internaltest.NewFakeNotifier()
	recHolder := setupstatus.New()
	RunAdvisorySetup(context.Background(), cfg, &recordingRunner{}, recHolder, recNotifier, io.Discard)
	wantOverall := recHolder.Snapshot().Overall

	// Real hub with NO subscriber: every poke is dropped, must not block or error, and the
	// terminal outcome is identical to the recorded run.
	hub := notify.New()
	if hub.SubscriberCount() != 0 {
		t.Fatalf("expected no subscriber, got %d", hub.SubscriberCount())
	}
	holder := setupstatus.New()
	done := make(chan struct{})
	go func() {
		RunAdvisorySetup(context.Background(), cfg, &recordingRunner{}, holder, hub, io.Discard)
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("advisory setup blocked forwarding with no subscriber (best-effort violated)")
	}

	if got := holder.Snapshot().Overall; got != wantOverall {
		t.Errorf("terminal overall with no subscriber = %q, want %q (identical to recorded run)", got, wantOverall)
	}
}

func TestAdvisoryRelaysFullUntruncatedOutputIndependentOfTail(t *testing.T) { // WK-01, WK-02
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, nil)) // apt-update + apt-install
	// apt-update output is far larger than the 4 KiB status tail bound so the relay-vs-tail
	// independence is observable: the full output reaches the sink while OutputTail stays capped.
	big := strings.Repeat("A", 5000) + "TAIL_END"
	rec := &recordingRunner{outputs: []string{big, "install-output"}}
	holder := setupstatus.New()
	var sink bytes.Buffer
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), &sink)

	relayed := sink.String()
	// The full, untruncated apt-update output is present on the relay sink (WK-01).
	if !strings.Contains(relayed, big) {
		t.Errorf("relay sink missing the full untruncated apt-update output")
	}
	// The status tail is still capped at outputTailLimit, proving relay-vs-tail independence (WK-02).
	updTail := stepByName(holder.Snapshot())["apt-update"].OutputTail
	if len(updTail) != outputTailLimit {
		t.Errorf("apt-update tail len = %d, want %d (status bound unchanged)", len(updTail), outputTailLimit)
	}
	if updTail != big[len(big)-outputTailLimit:] {
		t.Errorf("apt-update tail is not the last %d bytes of the output", outputTailLimit)
	}
}

func TestAdvisoryRelayFramingIsAttributable(t *testing.T) { // WK-01
	cfg := internaltest.MakeConfig(setupOpts(t, []string{"curl"}, nil)) // apt-update + apt-install
	// apt-update has real output; apt-install produces no output (empty-output step still framed).
	rec := &recordingRunner{outputs: []string{"update lines", ""}}
	var sink bytes.Buffer
	RunAdvisorySetup(context.Background(), cfg, rec, setupstatus.New(), internaltest.NewFakeNotifier(), &sink)

	relayed := sink.String()
	// Every executed step emits an attributable header and a footer carrying its outcome.
	for _, want := range []string{
		"===== setup step: apt-update (apt-get update) — output begins =====",
		"update lines",
		"===== setup step: apt-update — output end (status: succeeded) =====",
		"===== setup step: apt-install (apt-get install -y curl) — output begins =====",
		"===== setup step: apt-install — output end (status: succeeded) =====",
	} {
		if !strings.Contains(relayed, want) {
			t.Errorf("relay sink missing %q\n--- relayed ---\n%s", want, relayed)
		}
	}

	// Empty-output apt-install still emits both a header and a footer (clarification 3): the empty
	// body renders as a single blank line between the (newline-terminated) header and footer.
	emptyHeaderFooter := "===== setup step: apt-install (apt-get install -y curl) — output begins =====\n" +
		"\n" +
		"===== setup step: apt-install — output end (status: succeeded) =====\n"
	if !strings.Contains(relayed, emptyHeaderFooter) {
		t.Errorf("empty-output apt-install should still emit header and footer\n--- relayed ---\n%s", relayed)
	}
}

func TestAdvisoryRelayFooterShowsFailedAndSequenceContinues(t *testing.T) { // WK-01, WK-03
	cfg := internaltest.MakeConfig(setupOpts(t, nil, []string{"make broken", "make ok"}))
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	// Calls: 0=apt-update (ok), 1=setup-1 (fail), 2=setup-2 (ok). apt-install is skipped (no call,
	// no relay). The failed step's relayed footer must show status: failed and the sequence
	// continues to setup-2 (continue-through preserved with the relay present, WK-03).
	rec := &recordingRunner{failAt: map[int]bool{1: true}, outputs: []string{"", "setup1 boom", ""}}
	holder := setupstatus.New()
	var sink bytes.Buffer
	RunAdvisorySetup(context.Background(), cfg, rec, holder, internaltest.NewFakeNotifier(), &sink)

	steps := stepByName(holder.Snapshot())
	if steps["setup-1"].Status != contracts.SetupStepStatusFailed {
		t.Errorf("setup-1 status = %q, want failed", steps["setup-1"].Status)
	}
	if steps["setup-2"].Status != contracts.SetupStepStatusSucceeded {
		t.Errorf("setup-2 status = %q, want succeeded (continue-through with relay present)", steps["setup-2"].Status)
	}

	relayed := sink.String()
	if !strings.Contains(relayed, "setup1 boom") {
		t.Errorf("relay sink missing the failed step's output")
	}
	if !strings.Contains(relayed, "===== setup step: setup-1 — output end (status: failed) =====") {
		t.Errorf("failed step footer should show status: failed\n--- relayed ---\n%s", relayed)
	}
	// The skipped apt-install has no subprocess output and is not relayed.
	if strings.Contains(relayed, "setup step: apt-install") {
		t.Errorf("skipped apt-install should not be relayed (no subprocess output)\n--- relayed ---\n%s", relayed)
	}
	// The relayed setup-1 footer precedes the relayed setup-2 frame (sequence ordering preserved).
	failedFooter := strings.Index(relayed, "===== setup step: setup-1 — output end (status: failed) =====")
	setup2Header := strings.Index(relayed, "===== setup step: setup-2 (make ok) — output begins =====")
	if failedFooter < 0 || setup2Header < 0 || failedFooter > setup2Header {
		t.Errorf("setup-1 footer should precede setup-2 header in the relay\n--- relayed ---\n%s", relayed)
	}
}

func TestAdvisoryMissingCwdRecordFailedIsNotRelayed(t *testing.T) { // WK-01
	// A missing launch cwd makes each setup command fail via recordFailed (no subprocess), so it
	// has no command output and must not be relayed (clarification 3). apt-update still runs via
	// runStep and IS relayed, so the sink is not empty — assert specifically that the recordFailed
	// setup-N steps produced no relay frame.
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot: root,
		Setup:    []string{"make build", "make test"},
	})
	cfg.Env.Cwd = "does-not-exist"
	rec := &recordingRunner{}
	var sink bytes.Buffer
	RunAdvisorySetup(context.Background(), cfg, rec, setupstatus.New(), internaltest.NewFakeNotifier(), &sink)

	relayed := sink.String()
	// apt-update ran via runStep and is relayed (sanity: the sink is exercised, not just empty).
	if !strings.Contains(relayed, "===== setup step: apt-update (apt-get update) — output begins =====") {
		t.Errorf("apt-update should be relayed via runStep\n--- relayed ---\n%s", relayed)
	}
	// The missing-cwd recordFailed steps have no subprocess output and must not be relayed.
	for _, name := range []string{"setup-1", "setup-2"} {
		if strings.Contains(relayed, "setup step: "+name) {
			t.Errorf("missing-cwd recordFailed %s should not be relayed (no command output)\n--- relayed ---\n%s", name, relayed)
		}
	}
}

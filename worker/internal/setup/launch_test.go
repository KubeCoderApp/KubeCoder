package setup

import (
	"bytes"
	"log/slog"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstate"
)

// cdTarget parses the `cd <dir>` target out of the inner `bash -lc 'export … && cd <dir> && exec …'`
// command of the captured tmux launch spec. It returns "" if the spec or cd token is absent.
func cdTarget(t *testing.T, spec wexec.Spec) string {
	t.Helper()
	if len(spec.Args) == 0 {
		t.Fatalf("captured spec has no args")
	}
	inner := innerCommand(spec.Args) // the element after -lc; the set-titles chain now trails it (WK-02)
	for _, seg := range strings.Split(inner, "&&") {
		seg = strings.TrimSpace(seg)
		if rest, ok := strings.CutPrefix(seg, "cd "); ok {
			return strings.TrimSpace(rest)
		}
	}
	t.Fatalf("no `cd <dir>` token in inner command %q", inner)
	return ""
}

// TS-03-01 (WK-04 first leg): when the resolved cwd does not exist but cfg.WorkRoot does, the launch
// cd target falls back to cfg.WorkRoot.
func TestLaunchSessionFallsBackToWorkRoot(t *testing.T) {
	workRoot := t.TempDir() // exists
	home := t.TempDir()     // exists (SeedProjectTrust writes ~/.claude.json)
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: workRoot, Home: home})
	missing := filepath.Join(workRoot, "no-such-project") // NOT created

	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{true})
	if _, err := l.LaunchSession("claude", "", missing, session.NudgeNone); err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	if len(run.calls) != 1 {
		t.Fatalf("calls = %d, want 1", len(run.calls))
	}
	if got := cdTarget(t, run.calls[0]); got != workRoot {
		t.Errorf("cd target = %q, want the WorkRoot fallback %q (NOT the missing dir %q)", got, workRoot, missing)
	}
}

// TS-03-02 (WK-04 second leg): when BOTH the resolved cwd and cfg.WorkRoot are missing, the fallback
// chains to cfg.Home. WorkRoot must be a NON-EXISTENT temp path — the MakeConfig default
// WorkRoot:/work exists and would make cwdMissing(WorkRoot) false, masking the chain.
func TestLaunchSessionFallsBackToHomeWhenWorkRootMissing(t *testing.T) {
	workRoot := filepath.Join(t.TempDir(), "gone") // does NOT exist
	home := t.TempDir()                            // exists
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: workRoot, Home: home})
	missing := filepath.Join(workRoot, "no-such-project") // also missing

	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{true})
	if _, err := l.LaunchSession("claude", "", missing, session.NudgeNone); err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	if len(run.calls) != 1 {
		t.Fatalf("calls = %d, want 1", len(run.calls))
	}
	if got := cdTarget(t, run.calls[0]); got != home {
		t.Errorf("cd target = %q, want the Home fallback %q (WorkRoot missing -> Home)", got, home)
	}
}

// D091 on the OPTIMISTIC create path: the cwd-existence fallback is shared by both launch shapes, so a
// spawn into a missing resolved cwd degrades to the WorkRoot fallback (with the loud warning) exactly
// as the blocking launch does — only the survival WAIT moved off the create path, not the pre-launch
// work.
func TestSpawnSessionFallsBackToWorkRoot(t *testing.T) {
	workRoot := t.TempDir() // exists -> the fallback target
	home := t.TempDir()     // exists (SeedProjectTrust writes ~/.claude.json)
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: workRoot, Home: home})
	missing := filepath.Join(workRoot, "no-such-project") // NOT created

	buf := &bytes.Buffer{}
	orig := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelWarn})))
	t.Cleanup(func() { slog.SetDefault(orig) })

	run := &captureRunner{}
	l := NewLauncher(cfg, run)
	l.tmuxAlive = func(string) bool { return false }
	if err := l.SpawnSession("claude", missing, ""); err != nil {
		t.Fatalf("SpawnSession: %v", err)
	}
	if len(run.calls) != 1 {
		t.Fatalf("calls = %d, want 1", len(run.calls))
	}
	if got := cdTarget(t, run.calls[0]); got != workRoot {
		t.Errorf("cd target = %q, want the WorkRoot fallback %q (NOT the missing dir %q)", got, workRoot, missing)
	}
	if out := buf.String(); !strings.Contains(out, "level=WARN") || !strings.Contains(out, missing) {
		t.Errorf("expected the fallback WARN naming the missing cwd %q: %q", missing, out)
	}
}

// TS-03-03 (WK-05): the existence fallback emits a LOUD slog.Warn naming BOTH the missing resolved
// cwd AND the fallback dir actually used. Captured by swapping the DEFAULT logger; no t.Parallel()
// (slog.SetDefault is process-global).
func TestLaunchSessionWarnsNamingBothDirs(t *testing.T) {
	workRoot := t.TempDir() // exists -> the fallback target
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: workRoot, Home: home})
	missing := filepath.Join(workRoot, "no-such-project")

	buf := &bytes.Buffer{}
	orig := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelWarn})))
	t.Cleanup(func() { slog.SetDefault(orig) })

	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{true})
	if _, err := l.LaunchSession("claude", "", missing, session.NudgeNone); err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}

	out := buf.String()
	if !strings.Contains(out, "level=WARN") {
		t.Errorf("expected a WARN record, got: %q", out)
	}
	if !strings.Contains(out, missing) {
		t.Errorf("warning must name the missing resolved cwd %q: %q", missing, out)
	}
	if !strings.Contains(out, workRoot) {
		t.Errorf("warning must name the fallback dir actually used %q: %q", workRoot, out)
	}
}

// TS-04-01 (WK-06): a missing resolved cwd DEGRADES, not bricks. Drive the REAL setup.Launcher wired
// into a REAL session.Manager and run the launch-claude step through setupstate.RunSetup. With ALL
// the mandatory overrides (temp WorkRoot+Home, a genuinely-missing resolved cwd, forced survival,
// captured warning) the step lands done and the phase reaches ready — instead of failing and leaving
// the env stuck not-ready.
func TestLaunchClaudeStepDegradesOnMissingCwd(t *testing.T) {
	workRoot := t.TempDir() // exists -> the fallback target
	home := t.TempDir()     // exists
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: workRoot, Home: home})
	// Env.Cwd is a subdir NOT created under the temp WorkRoot, so LaunchCwd() (= resolveCwd("")
	// for a row carrying no recorded cwd) points at a genuinely missing dir on the temp FS.
	cfg.Env.Cwd = "no-such-project"
	missing := filepath.Join(workRoot, "no-such-project")

	buf := &bytes.Buffer{}
	orig := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelWarn})))
	t.Cleanup(func() { slog.SetDefault(orig) })

	// The registry resolves under the private state dir, not WorkRoot; its single row records no
	// cwd, so the launch resolves to the missing LaunchCwd() and takes the fallback.
	internaltest.SeedRegistry(t, t.TempDir(), contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusWasRunning},
	}})
	run := &captureRunner{}
	launcher := NewLauncher(cfg, run)
	launcher.tmuxAlive = func(string) bool { return false } // not already alive
	launcher.surviveOverride = func() bool { return true }  // force survival so the step lands done
	mgr := session.NewManager(cfg, launcher, session.NewReportHolder())

	state := setupstate.New([]string{"launch-claude"})
	setupstate.RunSetup([]setupstate.Step{
		{Name: "launch-claude", Enabled: true, Run: mgr.RestoreAll},
	}, state)

	snap := state.Snapshot()
	// (c) the env is no longer stuck not-ready: the step is done and the phase reached ready.
	if !snap.Ready || snap.Phase != setupstate.PhaseReady {
		t.Fatalf("snapshot = %+v, want ready/phase=ready (degrade-not-brick)", snap)
	}
	if len(snap.Steps) != 1 || snap.Steps[0].Status != contracts.StepStatusDone {
		t.Fatalf("steps = %+v, want launch-claude done", snap.Steps)
	}
	// (a) the WK-05 warning fired — PROVES the fallback branch ran (not the already-working path).
	out := buf.String()
	if !strings.Contains(out, "level=WARN") || !strings.Contains(out, missing) || !strings.Contains(out, workRoot) {
		t.Fatalf("expected the fallback WARN naming both %q and %q, got: %q", missing, workRoot, out)
	}
	// (b) the cd target is the FALLBACK dir (temp WorkRoot), NOT the missing dir.
	if len(run.calls) != 1 {
		t.Fatalf("calls = %d, want 1 launch", len(run.calls))
	}
	if got := cdTarget(t, run.calls[0]); got != workRoot {
		t.Errorf("cd target = %q, want the fallback %q (NOT the missing dir %q)", got, workRoot, missing)
	}
}

// TmuxAttached routes through the injectable attach seam (daemon-side attach detection, slice 075):
// a name in the scripted set reports attached, another reports not — no real tmux server.
func TestLauncherTmuxAttached(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	l := NewLauncher(cfg, &captureRunner{})
	l.tmuxAttached = func() map[string]bool { return map[string]bool{"claude": true} }
	if !l.TmuxAttached("claude") {
		t.Errorf("TmuxAttached(claude) = false, want true (a client is attached)")
	}
	if l.TmuxAttached("claude-2") {
		t.Errorf("TmuxAttached(claude-2) = true, want false (no client attached)")
	}
}

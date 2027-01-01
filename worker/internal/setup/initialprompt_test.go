package setup

import (
	"strings"
	"testing"

	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/tmuxtest"
)

// A seeded fresh launch carries the caller's instruction as the positional prompt Claude submits as
// the session's FIRST user turn, quoted into one token behind --dangerously-skip-permissions.
func TestBuildClaudeCommandFreshCarriesInitialPrompt(t *testing.T) {
	inner := innerCommand(BuildClaudeCommand("claude", "", "/work/proj", session.NudgeNone, "run the migration slice", ""))
	want := "claude --dangerously-skip-permissions 'run the migration slice'"
	if !strings.HasSuffix(inner, want) {
		t.Errorf("seeded fresh inner = %q, want it to end with %q", inner, want)
	}
}

// An unseeded fresh launch is byte-for-byte the launch it always was — the prompt is added, never a
// placeholder.
func TestBuildClaudeCommandFreshWithoutInitialPromptCarriesNone(t *testing.T) {
	inner := innerCommand(BuildClaudeCommand("claude", "", "/work/proj", session.NudgeNone, "", ""))
	if !strings.HasSuffix(inner, "exec claude --dangerously-skip-permissions") {
		t.Errorf("unseeded fresh inner = %q, want it to end at --dangerously-skip-permissions", inner)
	}
}

// A RESUME never carries an initial prompt, nudged or not: the resume's positional prompt is the
// nudge's alone, so a seed and a nudge can never both reach one argv.
func TestBuildClaudeCommandResumeNeverCarriesInitialPrompt(t *testing.T) {
	for _, nudge := range []session.Nudge{session.NudgeNone, session.NudgeInterrupted, session.NudgeQueued} {
		inner := innerCommand(BuildClaudeCommand("claude", "8c1f-abc", "/work/proj", nudge, "run the migration slice", ""))
		if strings.Contains(inner, "run the migration slice") {
			t.Errorf("resume inner for the %q nudge = %q, must carry no initial prompt", nudge, inner)
		}
	}
	nudged := innerCommand(BuildClaudeCommand("claude", "8c1f-abc", "/work/proj", session.NudgeInterrupted, "run the migration slice", ""))
	if !strings.Contains(nudged, "Automated platform notice") {
		t.Errorf("a seeded call must not cost the resume its nudge: %q", nudged)
	}
}

// The create path's spawn hands the instruction through to the argv it launches.
func TestSpawnSessionCarriesInitialPromptToArgv(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir()})
	run := &captureRunner{}
	l := NewLauncher(cfg, run)
	l.tmuxAlive = func(string) bool { return false }

	if err := l.SpawnSession("claude-2", cfg.LaunchCwd(), "run the migration slice"); err != nil {
		t.Fatalf("SpawnSession: %v", err)
	}
	if len(run.calls) != 1 {
		t.Fatalf("calls = %d, want 1", len(run.calls))
	}
	if inner := innerCommand(run.calls[0].Args); !strings.HasSuffix(inner, "'run the migration slice'") {
		t.Errorf("spawned inner = %q, want it to end with the quoted instruction", inner)
	}
}

// The seed argv reaches the real claude through a real login shell, with the instruction ONE
// argument. It needs a real shell to mean anything: an operator's instruction carries spaces,
// apostrophes and shell metacharacters, and an assertion on the composed string cannot tell a prompt
// that arrives whole from one the shell split into a dozen arguments and a stray command.
func TestSpawnSessionInitialPromptArgvReachesTheRealClaude(t *testing.T) {
	srv := tmuxtest.New(t)
	home := t.TempDir()
	cwd := t.TempDir()
	probe := newLaunchProbe(t, home)
	const seed = "Run the slice; don't ask, it's fine $(nothing)"

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	l := NewLauncher(cfg, wexec.OSRunner{})
	l.tmuxAlive = func(string) bool { return false }
	if err := l.SpawnSession("claude-2", cwd, seed); err != nil {
		t.Fatalf("SpawnSession: %v", err)
	}

	rec := probe.await(t, srv)
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude-2" {
		t.Fatalf("sessions after the seeded launch = %v, want [claude-2]", got)
	}
	want := []string{"--dangerously-skip-permissions", seed}
	if len(rec.args) != len(want) {
		t.Fatalf("seeded claude argv = %v, want %v", rec.args, want)
	}
	for i := range want {
		if rec.args[i] != want[i] {
			t.Fatalf("seeded claude argv = %v, want %v", rec.args, want)
		}
	}
}

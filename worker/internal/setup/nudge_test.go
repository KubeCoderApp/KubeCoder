package setup

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/tmuxtest"
)

// nudgeWording is the operator-settled restore nudge, copied here VERBATIM rather than referenced
// through the production constant: the ruling ships this text character for character, and an
// assertion against the constant under test would pass any reword.
const nudgeWording = "Automated platform notice: your environment was restarted mid-task — routine infrastructure, not the operator stopping you, and not caused by your work. The cause is already known and handled; do not investigate the restart or check logs or events. Continue your original task from where the transcript leaves off."

// A nudged resume carries the wording as the positional prompt Claude submits as a user turn, quoted
// into a single token behind --dangerously-skip-permissions.
func TestBuildClaudeCommandResumeCarriesNudge(t *testing.T) {
	cmd := BuildClaudeCommand("claude", "8c1f-abc", "/work/proj", session.NudgeInterrupted, "", "")
	inner := innerCommand(cmd)
	want := "claude --resume 8c1f-abc --dangerously-skip-permissions '" + nudgeWording + "'"
	if !strings.Contains(inner, want) {
		t.Errorf("nudged resume inner = %q, want it to carry %q", inner, want)
	}
}

// An un-nudged resume is the plain resume it always was — the prompt is added, never a placeholder.
func TestBuildClaudeCommandResumeWithoutNudgeCarriesNoPrompt(t *testing.T) {
	inner := innerCommand(BuildClaudeCommand("claude", "8c1f-abc", "/work/proj", session.NudgeNone, "", ""))
	if !strings.HasSuffix(inner, "claude --resume 8c1f-abc --dangerously-skip-permissions") {
		t.Errorf("un-nudged resume inner = %q, want it to end at --dangerously-skip-permissions", inner)
	}
}

// A fresh launch never carries a nudge even when asked: it has no transcript to continue.
func TestBuildClaudeCommandFreshNeverCarriesNudge(t *testing.T) {
	for _, nudge := range []session.Nudge{session.NudgeInterrupted, session.NudgeQueued} {
		inner := innerCommand(BuildClaudeCommand("claude", "", "/work/proj", nudge, "", ""))
		if strings.Contains(inner, "Automated platform notice") {
			t.Errorf("fresh inner for the %q nudge = %q, must carry none", nudge, inner)
		}
	}
}

// queuedWording is the nudge a session that queued one for itself gets, copied here VERBATIM for the
// same reason as nudgeWording: it ships character for character, and an assertion against the
// production constant would pass any reword.
const queuedWording = "Automated platform notice: the environment restart you queued a resume nudge for has happened. Continue your original task from where the transcript leaves off."

// The queued case is delivered with its OWN wording, quoted into a single token like the other.
func TestBuildClaudeCommandResumeCarriesTheQueuedNudge(t *testing.T) {
	inner := innerCommand(BuildClaudeCommand("claude", "8c1f-abc", "/work/proj", session.NudgeQueued, "", ""))
	want := "claude --resume 8c1f-abc --dangerously-skip-permissions '" + queuedWording + "'"
	if !strings.Contains(inner, want) {
		t.Errorf("queued-nudge resume inner = %q, want it to carry %q", inner, want)
	}
}

// The queued wording makes no claim about the CAUSE of the restart. The session queued the nudge
// ahead of a rollout of its own, so the two claims the interrupted wording makes — that the restart
// was not caused by the agent's work, and that its cause is known and handled — are both wrong here.
func TestQueuedNudgeMakesNoClaimAboutTheCause(t *testing.T) {
	for _, phrase := range []string{"not caused by your work", "already known and handled"} {
		if strings.Contains(session.NudgeQueued.Wording(), phrase) {
			t.Errorf("the queued nudge must not say %q: %s", phrase, session.NudgeQueued.Wording())
		}
	}
}

// A nudge rides the resume alone, whichever one it is. A --resume that does not survive relaunches
// FRESH keeping the slot (D049) — that session has no transcript to carry on from, so it must not be
// told to.
func TestLaunchSessionResumeFallbackDropsNudge(t *testing.T) {
	for _, nudge := range []session.Nudge{session.NudgeInterrupted, session.NudgeQueued} {
		t.Run(string(nudge), func(t *testing.T) {
			cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
			run := &captureRunner{}
			l := launcherWith(cfg, run, []bool{false, true})
			if _, err := l.LaunchSession("claude", "sess-1", cfg.LaunchCwd(), nudge); err != nil {
				t.Fatalf("LaunchSession: %v", err)
			}
			if len(run.calls) != 2 {
				t.Fatalf("calls = %d, want 2", len(run.calls))
			}
			if !strings.Contains(strings.Join(run.calls[0].Args, " "), "Automated platform notice") {
				t.Errorf("the resume should carry the nudge: %v", run.calls[0].Args)
			}
			if strings.Contains(strings.Join(run.calls[1].Args, " "), "Automated platform notice") {
				t.Errorf("the fresh fallback must not carry the nudge: %v", run.calls[1].Args)
			}
		})
	}
}

// The nudged resume argv reaches the real claude through a real login shell, with the wording ONE
// argument. It needs a real shell to mean anything: the text carries spaces and a semicolon, and an
// assertion on the composed string cannot tell a prompt that arrives whole from one the shell split
// into a dozen arguments and a stray command.
func TestLaunchTmuxNudgeArgvReachesTheRealClaude(t *testing.T) {
	srv := tmuxtest.New(t)
	home := t.TempDir()
	cwd := filepath.Join(t.TempDir(), "proj")
	if err := os.MkdirAll(cwd, 0o755); err != nil {
		t.Fatal(err)
	}
	probe := newLaunchProbe(t, home)

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	l := NewLauncher(cfg, wexec.OSRunner{})
	if err := l.launchTmux("claude-2", "8c1f-abc", cwd, session.NudgeInterrupted, ""); err != nil {
		t.Fatalf("launchTmux: %v", err)
	}

	rec := probe.await(t, srv)
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude-2" {
		t.Fatalf("sessions after the nudged resume launch = %v, want [claude-2]", got)
	}
	want := []string{"--resume", "8c1f-abc", "--dangerously-skip-permissions", nudgeWording}
	if len(rec.args) != len(want) {
		t.Fatalf("nudged claude argv = %v, want %v", rec.args, want)
	}
	for i := range want {
		if rec.args[i] != want[i] {
			t.Errorf("nudged claude argv[%d] = %q, want %q", i, rec.args[i], want[i])
		}
	}
}

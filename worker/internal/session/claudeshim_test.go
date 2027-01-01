package session

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
)

// This file anchors the `claude` shim's interactive mode to the binary it stands in for: what this
// package's readers derive from a shim session's artefacts must be what they derive from the
// captures the shim replays (worker/internal/claudeshim/goldens). The status verdict and the
// whole-file title derivation are unexported, which is why the assertion lives here rather than in
// the shim's own suite. The import direction is one-way: claudeshim knows nothing about the worker.

// shimSession is one interactive shim session's artefacts: the home it wrote into, the cwd it ran
// in, and the home its SessionStart hook copied the status file into — the live file is removed
// when the process ends, as the real binary's is, so a hook run is where a reader can still see it.
type shimSession struct {
	home       string
	cwd        string
	statusHome string
}

// runShimSession runs one interactive session to completion with a single typed turn.
func runShimSession(t *testing.T, prompt string) shimSession {
	t.Helper()
	s := shimSession{home: t.TempDir(), cwd: t.TempDir(), statusHome: t.TempDir()}

	sessions := filepath.Join(s.statusHome, ".claude", claudeStatusSubdir)
	registerShimHook(t, filepath.Join(s.home, ".claude", "settings.json"),
		"mkdir -p "+sessions+` && cp "$HOME"/.claude/sessions/*.json `+sessions)

	var stdout, stderr bytes.Buffer
	status := claudeshim.RunInteractive(claudeshim.Options{
		Args:                []string{"claude", "--dangerously-skip-permissions"},
		Stdin:               strings.NewReader(prompt + "\n"),
		Stdout:              &stdout,
		Stderr:              &stderr,
		Env:                 []string{"HOME=" + s.home},
		Cwd:                 s.cwd,
		Pid:                 os.Getpid(),
		ManagedSettingsPath: filepath.Join(t.TempDir(), "managed-settings.json"),
	})
	if status != 0 {
		t.Fatalf("the shim exited %d: %s", status, stderr.String())
	}
	return s
}

// registerShimHook writes a settings file registering one SessionStart command hook, in the shape
// the worker's own registration takes (hookRegistration, internal/setup/claude.go).
func registerShimHook(t *testing.T, path, command string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatalf("creating the settings directory: %v", err)
	}
	body := fmt.Sprintf(`{"hooks":{"SessionStart":[{"hooks":[{"type":"command","command":%q}]}]}}`, command)
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatalf("writing the settings: %v", err)
	}
}

// seedShimGolden writes one of the shim's captures to path, verbatim.
func seedShimGolden(t *testing.T, path, golden string) {
	t.Helper()
	body, err := claudeshim.Golden(golden)
	if err != nil {
		t.Fatalf("reading golden %s: %v", golden, err)
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, body, 0o644); err != nil {
		t.Fatal(err)
	}
}

// onlySession is the single session an activity snapshot holds: its id and the verdict. A snapshot
// with no entry at all is the failure the assertion is about — the reader dropped the file.
func onlySession(t *testing.T, activity claudeActivity) (string, bool) {
	t.Helper()
	if len(activity) != 1 {
		t.Fatalf("the reader took %d sessions from the status directory, want exactly one", len(activity))
	}
	for id, verdict := range activity {
		return id, verdict.working
	}
	return "", false
}

// TestShimStatusFileReadsAsTheCaptureDoes: the activity reader takes the shim's status file exactly
// as it takes the capture of a real one — matched on the sessionId inside it, judged not working.
func TestShimStatusFileReadsAsTheCaptureDoes(t *testing.T) {
	session := runShimSession(t, "what does the reader see")

	captureHome := t.TempDir()
	seedShimGolden(t, filepath.Join(captureHome, ".claude", claudeStatusSubdir, "424242.json"),
		claudeshim.GoldenStatusInteractive)

	shimID, shimWorking := onlySession(t, readClaudeActivity(session.statusHome))
	captureID, captureWorking := onlySession(t, readClaudeActivity(captureHome))

	if shimWorking != captureWorking {
		t.Errorf("the shim's session reads as working=%v, the capture's as %v", shimWorking, captureWorking)
	}
	if shimWorking {
		t.Error("an idle session read as still working: a restart would claim it was interrupted")
	}
	if shimID == captureID {
		t.Errorf("the shim replayed the capture's session id %q", shimID)
	}
	if readClaudeActivity(session.statusHome).evidence("interactive-1", shimID).working {
		t.Error("the capture's evidence said the session was working")
	}
}

// TestShimTranscriptDerivesWhatTheCaptureDoes: both readers over a shim session's transcript — the
// whole-file title derivation, through the titler's cached path as the manager reaches it, and the
// bounded tail scan behind DeriveLastActivity — resolve what they resolve from the capture.
func TestShimTranscriptDerivesWhatTheCaptureDoes(t *testing.T) {
	before := time.Now().Add(-time.Hour)
	session := runShimSession(t, "count the beans")
	sessionID, _ := onlySession(t, readClaudeActivity(session.statusHome))

	capturePath := filepath.Join(t.TempDir(), "transcript_interactive.jsonl")
	seedShimGolden(t, capturePath, claudeshim.GoldenTranscriptInteractive)

	want := deriveTranscriptTitle(capturePath)
	if want == "" {
		t.Fatal("the capture resolves no title: the assertion below would pass on any transcript")
	}
	if got := deriveTranscriptTitle(transcriptPath(session.home, sessionID, session.cwd)); got != want {
		t.Errorf("the shim's transcript derives the title %q, the capture %q", got, want)
	}
	titler := NewTranscriptTitler(&config.Config{Home: session.home})
	if got := titler.Title("interactive-1", sessionID, session.cwd); got != want {
		t.Errorf("the titler resolved %q, want %q", got, want)
	}

	captureHome := t.TempDir()
	body, err := os.ReadFile(capturePath)
	if err != nil {
		t.Fatal(err)
	}
	writeTranscriptAt(t, captureHome, session.cwd, "capture", string(body))
	if got := DeriveLastActivity(captureHome, "capture", session.cwd, before); got.Equal(before) {
		t.Error("the capture carries no timestamp the tail scan reads")
	}
	got := DeriveLastActivity(session.home, sessionID, session.cwd, before)
	if !got.After(before) {
		t.Errorf("last activity = %v, want the session's own turn stamps", got)
	}
}

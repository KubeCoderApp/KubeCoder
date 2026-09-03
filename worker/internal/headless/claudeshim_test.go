package headless

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/claudeshim"
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// This file is what anchors the shim to the binary it stands in for: the parsers a turn runs on —
// the condenser and the turn tracker, which export nothing, so the assertion has to live in their
// own package — must derive the same values from the shim's output as from the capture the shim
// replays. The import direction is one-way: claudeshim knows nothing about the worker.

// shimVerdict is what a turn's parsers derive from one stream: the condensed lines the engine
// appends, the event shape the tracker walks, the session id it captures for `--resume`, the result
// it reports, and where the terminal result falls.
type shimVerdict struct {
	lines      []string
	shape      []string
	sessionID  string
	result     string
	isError    bool
	terminalAt int
}

// deriveVerdict runs one stream through exactly the parsers runTurn drives.
//
// The hook pair a stream opens with is dropped from both sides: which SessionStart hooks fire is
// the runtime's business, not the stream's, and is the one difference between a capture (taken in a
// container with a managed hook registered) and a replay of it.
func deriveVerdict(t *testing.T, stream []string) shimVerdict {
	t.Helper()
	processor := newStreamProcessor(constClock(time.Unix(1000, 0)))
	tracker := newTurnTracker()
	verdict := shimVerdict{terminalAt: -1}
	for i, line := range stream {
		obj, ok := parseObj(line)
		if !ok {
			t.Fatalf("line %d is not a stream-json event: %s", i+1, line)
		}
		if isHookStreamEvent(obj) {
			continue
		}
		if sid := extractSessionID(obj); sid != "" && verdict.sessionID == "" {
			verdict.sessionID = sid
		}
		if text, isError, isResult := extractResult(obj); isResult {
			verdict.result, verdict.isError = text, isError
		}
		if tracker.observe(obj) && verdict.terminalAt < 0 {
			verdict.terminalAt = len(verdict.shape)
		}
		verdict.shape = append(verdict.shape, getStr(obj, "type")+"/"+getStr(obj, "subtype"))
		verdict.lines = append(verdict.lines, processor.processLine(line)...)
	}
	return verdict
}

func isHookStreamEvent(obj map[string]any) bool {
	if getStr(obj, "type") != "system" {
		return false
	}
	subtype := getStr(obj, "subtype")
	return subtype == "hook_started" || subtype == "hook_response"
}

// shimRun drives one prompt through the shim in-process — no binary, no engine — and returns the
// stdout lines a turn would read plus the status the process ends on. The argv is buildArgv's own,
// so a worker-side argv change the shim has not been taught turns this red (the shim exits 2 and
// emits nothing) rather than passing silently.
func shimRun(t *testing.T, prompt string) ([]string, int) {
	t.Helper()
	envelope, err := userEnvelope(prompt)
	if err != nil {
		t.Fatalf("userEnvelope: %v", err)
	}
	var stdout, stderr bytes.Buffer
	status := claudeshim.RunHeadless(claudeshim.Options{
		Args:                buildArgv(argvOptions{}),
		Stdin:               bytes.NewReader(envelope),
		Stdout:              &stdout,
		Stderr:              &stderr,
		Env:                 []string{"HOME=" + t.TempDir()},
		Cwd:                 t.TempDir(),
		Pid:                 os.Getpid(),
		ManagedSettingsPath: filepath.Join(t.TempDir(), "managed-settings.json"),
	})
	if stderr.Len() > 0 {
		t.Fatalf("the shim reported: %s", stderr.String())
	}
	return splitStream(stdout.String()), status
}

func goldenStream(t *testing.T, name string) []string {
	t.Helper()
	body, err := claudeshim.Golden(name)
	if err != nil {
		t.Fatalf("reading golden %s: %v", name, err)
	}
	return splitStream(string(body))
}

func splitStream(body string) []string {
	var lines []string
	for _, line := range strings.Split(body, "\n") {
		if strings.TrimSpace(line) != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

// TestShimStreamsAgreeWithTheCaptures: for each scenario the shim scripts, what the worker's
// parsers derive from the shim's stream is what they derive from the capture it replays. The
// prompts are chosen so the model's answer is the captured one — the unscripted turn echoes its
// prompt back, the two scripted ones replay their capture's own text.
func TestShimStreamsAgreeWithTheCaptures(t *testing.T) {
	cases := []struct {
		name   string
		prompt string
		golden string
		status int
	}{
		{"successful turn", "hello from the capture", claudeshim.GoldenHeadlessSuccess, 0},
		{"error turn", "!fail", claudeshim.GoldenHeadlessError, 1},
		{"background-task turn", "!task", claudeshim.GoldenHeadlessTask, 0},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			stream, status := shimRun(t, tc.prompt)
			if status != tc.status {
				t.Fatalf("the shim exited %d, want the capture's %d", status, tc.status)
			}

			got := deriveVerdict(t, stream)
			want := deriveVerdict(t, goldenStream(t, tc.golden))

			if strings.Join(got.shape, ",") != strings.Join(want.shape, ",") {
				t.Errorf("event shape:\n got %v\nwant %v", got.shape, want.shape)
			}
			if strings.Join(got.lines, "\n") != strings.Join(want.lines, "\n") {
				t.Errorf("condensed lines:\n got %v\nwant %v", got.lines, want.lines)
			}
			if got.terminalAt != want.terminalAt {
				t.Errorf("terminal result at event %d, want %d", got.terminalAt, want.terminalAt)
			}
			if got.terminalAt < 0 {
				t.Error("no terminal result: the engine would wait for EOF")
			}
			if got.result != want.result || got.isError != want.isError {
				t.Errorf("result = (%q, error=%v), want (%q, error=%v)", got.result, got.isError, want.result, want.isError)
			}
			if got.sessionID == "" {
				t.Error("the stream carries no session id to resume from")
			}
			if got.sessionID == want.sessionID {
				t.Errorf("the shim replayed the capture's session id %q", got.sessionID)
			}
		})
	}
}

// TestShimHeadlessTranscriptTitles: a headless session's display title comes from the transcript
// the process writes (ListViews, snapshot), so the shim writes one — and the worker's own deriver
// resolves this turn's prompt from it, as it does from the capture.
func TestShimHeadlessTranscriptTitles(t *testing.T) {
	home := t.TempDir()
	cwd := t.TempDir()
	envelope, err := userEnvelope("count the beans")
	if err != nil {
		t.Fatalf("userEnvelope: %v", err)
	}
	var stdout, stderr bytes.Buffer
	if status := claudeshim.RunHeadless(claudeshim.Options{
		Args:                buildArgv(argvOptions{}),
		Stdin:               bytes.NewReader(envelope),
		Stdout:              &stdout,
		Stderr:              &stderr,
		Env:                 []string{"HOME=" + home},
		Cwd:                 cwd,
		Pid:                 os.Getpid(),
		ManagedSettingsPath: filepath.Join(t.TempDir(), "managed-settings.json"),
	}); status != 0 {
		t.Fatalf("the shim exited %d: %s", status, stderr.String())
	}

	sessionID := deriveVerdict(t, splitStream(stdout.String())).sessionID
	titler := session.NewTranscriptTitler(&config.Config{Home: home})
	if got := titler.Title("headless-1", sessionID, cwd); got != "count the beans" {
		t.Errorf("title = %q, want the turn's prompt", got)
	}

	before := time.Now().Add(-time.Hour)
	if got := session.DeriveLastActivity(home, sessionID, cwd, before); !got.After(before) {
		t.Errorf("last activity = %v, want the transcript's own stamp", got)
	}
}

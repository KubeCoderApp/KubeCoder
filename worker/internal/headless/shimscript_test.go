package headless

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
)

// The shim's own answer is the script the worker's happy-path tests run on. One place produces a
// turn's stdout and every consumer takes its bytes from here — the fake process runOneTurn drives,
// the spawner-contract suite's scripted spawner, and the reader-agreement tests — so what the
// engine is tested against in-process is what a real process emits. The argv is buildArgv's own, so
// a worker-side argv change the shim has not been taught turns all of them red (the shim exits 2
// and emits nothing) rather than passing silently.
//
// The edge-case engine tests stay hand-scripted: a cancel inside the spawn, an orphaned turn, a
// torn line are interleavings a real process cannot be made to produce on demand.

// shimTurn is one headless turn answered by the shim in-process — no binary, no engine.
type shimTurn struct {
	// opts are the session knobs the worker's argv carries; resume pins the session id the stream
	// reports, as it does for the real binary.
	opts argvOptions
	// prompt is the turn's user message. An unscripted prompt comes back as the answer, so a caller
	// reading the result text is reading its own turn's.
	prompt string
	// home and cwd are where the shim writes its transcript and what `system/init` reports. Empty
	// takes a fresh temporary directory — no test writes into the developer's own ~/.claude.
	home string
	cwd  string
}

// run answers the turn and returns the stdout lines the engine's reader would see plus the status
// the process ends on. Anything on stderr fails the test.
func (turn shimTurn) run(t *testing.T) ([]string, int) {
	t.Helper()
	envelope, err := userEnvelope(turn.prompt)
	if err != nil {
		t.Fatalf("userEnvelope: %v", err)
	}
	home, cwd := turn.home, turn.cwd
	if home == "" {
		home = t.TempDir()
	}
	if cwd == "" {
		cwd = t.TempDir()
	}
	var stdout, stderr bytes.Buffer
	status := claudeshim.RunHeadless(claudeshim.Options{
		Args:   buildArgv(turn.opts),
		Stdin:  bytes.NewReader(envelope),
		Stdout: &stdout,
		Stderr: &stderr,
		Env:    []string{"HOME=" + home},
		Cwd:    cwd,
		Pid:    os.Getpid(),
		// Hook discovery is pointed at a path no test writes: a run must never fire the hooks the
		// container's real managed settings register.
		ManagedSettingsPath: filepath.Join(t.TempDir(), "managed-settings.json"),
	})
	if stderr.Len() > 0 {
		t.Fatalf("the shim reported: %s", stderr.String())
	}
	return splitStream(stdout.String()), status
}

// splitStream splits a stream-json body into its non-empty lines.
func splitStream(body string) []string {
	var lines []string
	for _, line := range strings.Split(body, "\n") {
		if strings.TrimSpace(line) != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

// streamShapes reduces a stream to its `type/subtype` sequence, dropping the pair a hook run is
// reported through: which SessionStart hooks fire is the runtime's business, not the stream's, and
// is the one difference between a run in a container that registers one and a run in a container
// that does not.
func streamShapes(t *testing.T, stream []string) []string {
	t.Helper()
	var shapes []string
	for i, line := range stream {
		obj, ok := parseObj(line)
		if !ok {
			t.Fatalf("line %d is not a whole stream-json event: %s", i+1, line)
		}
		if isHookStreamEvent(obj) {
			continue
		}
		shapes = append(shapes, eventShape(obj))
	}
	return shapes
}

// eventShape is one event's `type/subtype` — the shape an assertion compares rather than the whole
// captured body.
func eventShape(obj map[string]any) string {
	return getStr(obj, "type") + "/" + getStr(obj, "subtype")
}

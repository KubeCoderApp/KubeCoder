package headless

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// Every engine test but the end-to-end ones drives a fake behind the four-method seam (process,
// process.go). This file is what makes that fake trustworthy: ONE scenario set, run against the
// fake the engine tests drive AND against osSpawn plus the shim binary. A property only the fake
// has is a property runTurn must not rely on; a property only the real one has is a hole in the
// fake. The scenarios are the properties runTurn takes for granted — whole ordered lines up to the
// terminal result, a process that outlives that result until stdin is closed, and a Kill that
// closes the line stream.

// contractTimeout bounds every wait: a property that has not held by then has not held.
const contractTimeout = 10 * time.Second

// scriptedSpawn is the engine tests' fake as a whole spawner: a fakeProcess emitting the shim's own
// answer to the turn's prompt, then holding its line stream open until CloseStdin or Kill — the
// behaviour every hand-driven fakeProcess in this package models.
func scriptedSpawn(t *testing.T) spawnFunc {
	t.Helper()
	return func(ctx context.Context, argv []string, cwd string, env []string, _ *sandbox.Scope, prompt string) (process, error) {
		lines, _ := shimTurn{prompt: prompt}.run(t)
		p := newFakeProcess()
		// Mirror osSpawn: the turn ctx owns the kill from the moment the process exists.
		go func() {
			<-ctx.Done()
			p.Kill()
		}()
		// A message written into the open stdin is answered with a turn of its own; the process
		// reported its hooks once, at session start.
		p.onWrite = func(message string) {
			answer, _ := shimTurn{prompt: message}.run(t)
			for _, line := range answer {
				if obj, _ := parseObj(line); !isHookStreamEvent(obj) {
					p.emit(line)
				}
			}
		}
		for _, line := range lines {
			p.emit(line)
		}
		return p, nil
	}
}

// spawnOne spawns one turn the way Send does — buildArgv's argv, buildEnv's environment, a real
// cwd — and returns the process. HOME is a temporary directory, because the shim writes a
// transcript into the environment it is handed.
func spawnOne(t *testing.T, spawn spawnFunc, prompt string) process {
	t.Helper()
	t.Setenv("HOME", t.TempDir())
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	proc, err := spawn(ctx, buildArgv(argvOptions{}), t.TempDir(), buildEnv(envOptions{}), nil, prompt)
	if err != nil {
		t.Fatalf("spawn: %v", err)
	}
	return proc
}

// readToTerminal reads the process's lines up to and including the turn's terminal result — the
// engine's own loop, stopping where runTurn stops.
func readToTerminal(t *testing.T, proc process) []string {
	t.Helper()
	tracker := newTurnTracker()
	var lines []string
	for {
		select {
		case line, ok := <-proc.Lines():
			if !ok {
				t.Fatalf("the line stream closed after %d lines, before the terminal result", len(lines))
			}
			obj, parsed := parseObj(line)
			if !parsed {
				t.Fatalf("line %d is not a whole stream-json event: %s", len(lines)+1, line)
			}
			lines = append(lines, line)
			if tracker.observe(obj) {
				return lines
			}
		case <-time.After(contractTimeout):
			t.Fatalf("no terminal result within %s", contractTimeout)
		}
	}
}

// drain ranges the line stream to close, as runTurn does after a turn.
func drain(t *testing.T, proc process) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		defer close(done)
		for range proc.Lines() {
		}
	}()
	select {
	case <-done:
	case <-time.After(contractTimeout):
		t.Fatalf("the line stream never closed: runTurn's drain would hang")
	}
}

// contractScenarios are the seam's properties, each run against both implementations.
var contractScenarios = []struct {
	name string
	run  func(t *testing.T, spawn spawnFunc)
}{
	{"whole ordered lines answer the turn's own prompt", func(t *testing.T, spawn spawnFunc) {
		const prompt = "contract prompt"
		lines := readToTerminal(t, spawnOne(t, spawn, prompt))

		want, _ := shimTurn{prompt: prompt}.run(t)
		got, expected := streamShapes(t, lines), streamShapes(t, want)
		if strings.Join(got, ",") != strings.Join(expected, ",") {
			t.Errorf("event shape:\n got %v\nwant %v", got, expected)
		}
		verdict := deriveVerdict(t, lines)
		if verdict.result != prompt {
			t.Errorf("result = %q, want the prompt the envelope carried", verdict.result)
		}
		if verdict.sessionID == "" {
			t.Error("the stream carries no session id to resume from")
		}
	}},

	{"the process outlives its terminal result and exits when stdin closes", func(t *testing.T, spawn spawnFunc) {
		proc := spawnOne(t, spawn, "contract prompt")
		readToTerminal(t, proc)

		// The engine leaves stdin open across a turn and writes the next turn's envelope to it: a
		// process that exited at its own terminal result would have taken that stdin with it.
		select {
		case _, ok := <-proc.Lines():
			if !ok {
				t.Fatal("the line stream closed at the terminal result, before CloseStdin")
			}
		case <-time.After(250 * time.Millisecond):
		}

		if err := proc.CloseStdin(); err != nil {
			t.Fatalf("CloseStdin: %v", err)
		}
		drain(t, proc)

		waited := make(chan error, 1)
		go func() { waited <- proc.Wait() }()
		select {
		case err := <-waited:
			if err != nil {
				t.Errorf("Wait after CloseStdin = %v, want a clean exit", err)
			}
		case <-time.After(contractTimeout):
			t.Fatalf("the process did not exit within %s of CloseStdin", contractTimeout)
		}
	}},

	// The worker's nudge and a sender's late message ride this: a message written after the terminal
	// result is answered with a turn of its own, opening on `system`/`init` as the turn the engine
	// knows for the nudge's.
	{"a message written into the open stdin runs as a turn of its own", func(t *testing.T, spawn spawnFunc) {
		proc := spawnOne(t, spawn, "contract prompt")
		readToTerminal(t, proc)

		// The nudge's envelope, then a sender's message marked as the user's own.
		for _, build := range []func(string) ([]byte, error){userEnvelope, humanEnvelope} {
			const message = "written after the terminal result"
			envelope, err := build(message)
			if err != nil {
				t.Fatalf("building the envelope: %v", err)
			}
			if err := proc.WriteEnvelope(envelope); err != nil {
				t.Fatalf("WriteEnvelope: %v", err)
			}
			lines := readToTerminal(t, proc)
			if shapes := streamShapes(t, lines); shapes[0] != "system/init" {
				t.Errorf("the written message's turn opens on %s, want system/init", shapes[0])
			}
			if verdict := deriveVerdict(t, lines); verdict.result != message {
				t.Errorf("result = %q, want the written message's own answer", verdict.result)
			}
		}
	}},

	{"Kill closes the line stream", func(t *testing.T, spawn spawnFunc) {
		proc := spawnOne(t, spawn, "contract prompt")
		killed := make(chan struct{})
		go func() {
			proc.Kill()
			close(killed)
		}()
		select {
		case <-killed:
		case <-time.After(contractTimeout):
			t.Fatalf("Kill did not return within %s", contractTimeout)
		}
		drain(t, proc)
	}},
}

// TestSpawnerContract runs the scenario set against both implementations of the seam.
func TestSpawnerContract(t *testing.T) {
	implementations := []struct {
		name  string
		spawn func(t *testing.T) spawnFunc
	}{
		{"the fake the engine tests drive", scriptedSpawn},
		{"osSpawn and the shim binary", func(t *testing.T) spawnFunc {
			shimOnPath(t)
			return osSpawn
		}},
	}

	for _, impl := range implementations {
		for _, scenario := range contractScenarios {
			t.Run(impl.name+"/"+scenario.name, func(t *testing.T) {
				scenario.run(t, impl.spawn(t))
			})
		}
	}
}

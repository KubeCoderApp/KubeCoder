package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"syscall"
	"testing"
	"time"
)

// shimBinary is the binary under test. The suite builds it itself — no test depends on one an
// environment installed.
var shimBinary string

func TestMain(m *testing.M) {
	dir, err := os.MkdirTemp("", "claude-shim-test")
	if err != nil {
		fmt.Fprintf(os.Stderr, "claude-shim test: %v\n", err)
		os.Exit(1)
	}
	shimBinary = filepath.Join(dir, "claude")
	if out, err := exec.Command("go", "build", "-o", shimBinary, ".").CombinedOutput(); err != nil {
		fmt.Fprintf(os.Stderr, "building the shim: %v\n%s", err, out)
		os.RemoveAll(dir)
		os.Exit(1)
	}
	status := m.Run()
	os.RemoveAll(dir)
	os.Exit(status)
}

// shimProcess is one running binary with its stdin held open — as the engine holds a turn's and a
// tmux pane holds a session's — and its stdout on a pipe the parent owns, so reaping never closes it
// under a read.
type shimProcess struct {
	cmd    *exec.Cmd
	home   string
	stdin  *os.File
	stdout *os.File
	lines  *bufio.Reader
	done   chan error
	reaped bool
}

func startShim(t *testing.T, argv ...string) *shimProcess {
	t.Helper()
	stdinR, stdinW, err := os.Pipe()
	if err != nil {
		t.Fatalf("stdin pipe: %v", err)
	}
	stdoutR, stdoutW, err := os.Pipe()
	if err != nil {
		t.Fatalf("stdout pipe: %v", err)
	}

	p := &shimProcess{
		cmd:    exec.Command(shimBinary, argv...),
		home:   t.TempDir(),
		stdin:  stdinW,
		stdout: stdoutR,
		lines:  bufio.NewReader(stdoutR),
		done:   make(chan error, 1),
	}
	p.cmd.Dir = t.TempDir()
	p.cmd.Env = []string{"HOME=" + p.home, "PATH=" + os.Getenv("PATH")}
	p.cmd.Stdin = stdinR
	p.cmd.Stdout = stdoutW
	p.cmd.Stderr = os.Stderr
	if err := p.cmd.Start(); err != nil {
		t.Fatalf("starting the shim: %v", err)
	}
	stdinR.Close()
	stdoutW.Close()
	go func() { p.done <- p.cmd.Wait() }()

	t.Cleanup(func() {
		_ = p.cmd.Process.Kill()
		if !p.reaped {
			<-p.done
			p.reaped = true
		}
		p.stdin.Close()
		p.stdout.Close()
	})
	return p
}

// reap waits for the process to exit and returns how it ended, failing the test if it outlives
// within.
func (p *shimProcess) reap(t *testing.T, within time.Duration) *os.ProcessState {
	t.Helper()
	if !p.reaped {
		select {
		case <-p.done:
			p.reaped = true
		case <-time.After(within):
			t.Fatalf("the shim was still running %s after the signal", within)
		}
	}
	return p.cmd.ProcessState
}

// readResult reads stdout until the turn's terminal `result` event, so the caller knows the process
// is past argv parsing and back in its read loop.
func (p *shimProcess) readResult(t *testing.T) {
	t.Helper()
	if err := p.stdout.SetReadDeadline(time.Now().Add(30 * time.Second)); err != nil {
		t.Fatalf("stdout deadline: %v", err)
	}
	for {
		line, err := p.lines.ReadString('\n')
		if err != nil {
			t.Fatalf("reading the shim's stdout: %v", err)
		}
		var event struct {
			Type string `json:"type"`
		}
		if err := json.Unmarshal([]byte(line), &event); err != nil {
			t.Fatalf("stdout line is not JSON (%v): %s", err, line)
		}
		if event.Type == "result" {
			return
		}
	}
}

// TestHeadlessRunEndsOnSIGTERM pins the disposition the engine's Kill relies on: it sends SIGTERM
// and only escalates to SIGKILL after killGrace (worker/internal/headless/process.go), so a headless
// shim that catches the signal instead of dying on it costs every interrupt, session end and idle
// reap the whole grace window.
func TestHeadlessRunEndsOnSIGTERM(t *testing.T) {
	p := startShim(t,
		"--print", "--verbose", "--dangerously-skip-permissions",
		"--input-format", "stream-json", "--output-format", "stream-json")

	envelope, err := json.Marshal(map[string]any{
		"type":    "user",
		"message": map[string]any{"role": "user", "content": "hello"},
	})
	if err != nil {
		t.Fatalf("marshalling the envelope: %v", err)
	}
	if _, err := p.stdin.Write(append(envelope, '\n')); err != nil {
		t.Fatalf("writing the turn's prompt: %v", err)
	}
	p.readResult(t)

	if err := p.cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatalf("signalling the shim: %v", err)
	}
	state := p.reap(t, 5*time.Second)
	wait, ok := state.Sys().(syscall.WaitStatus)
	if !ok {
		t.Fatalf("wait status is %T", state.Sys())
	}
	if !wait.Signaled() || wait.Signal() != syscall.SIGTERM {
		t.Errorf("the run ended as %v, want death by SIGTERM", state)
	}
}

// TestInteractiveRunEndsOnSIGTERM is the other half: an interactive run does catch the signal, ends
// at 0 as it does on stdin's EOF, and takes its status file with it — a file left behind claims a
// session the pod no longer runs.
func TestInteractiveRunEndsOnSIGTERM(t *testing.T) {
	p := startShim(t, "--dangerously-skip-permissions")

	status := filepath.Join(p.home, ".claude", "sessions", strconv.Itoa(p.cmd.Process.Pid)+".json")
	deadline := time.Now().Add(30 * time.Second)
	for {
		if _, err := os.Stat(status); err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("the session wrote no status file at %s", status)
		}
		time.Sleep(10 * time.Millisecond)
	}

	if err := p.cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatalf("signalling the shim: %v", err)
	}
	state := p.reap(t, 5*time.Second)
	if !state.Exited() || state.ExitCode() != 0 {
		t.Errorf("the run ended as %v, want a clean exit at 0", state)
	}
	if _, err := os.Stat(status); !os.IsNotExist(err) {
		t.Errorf("the status file survived the run: %v", err)
	}
}

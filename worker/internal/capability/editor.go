package capability

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

const (
	// editorBinary is the VS Code CLI the dev image ships; `serve-web` is its web server.
	editorBinary = "code"
	// editorBasePathPrefix is joined with the env id into the path the editor serves under,
	// /code/<env id>. The id, never the display name, so a rename moves nothing.
	editorBasePathPrefix = "/code/"
	// editorProbeInterval is how often the supervisor tries a starting editor's socket.
	editorProbeInterval = 250 * time.Millisecond
	// editorProbeTimeout bounds one connection attempt to the socket.
	editorProbeTimeout = time.Second
	// editorReapGrace is how long what an exited editor left behind gets after SIGTERM before the
	// supervisor sends SIGKILL.
	editorReapGrace = 5 * time.Second
)

// The editor restarts on sshd's backoff: a run that came up resets the delay to the minimum.
const (
	editorRestartBackoffMin = sshdRestartBackoffMin
	editorRestartBackoffMax = sshdRestartBackoffMax
)

// editorProc is an abstract handle over the spawned `code serve-web` so the supervision loop is
// testable without the real editor.
type editorProc interface {
	// Output is the editor's merged stdout and stderr.
	Output() io.Reader
	// Done is closed once the process has exited.
	Done() <-chan struct{}
	// Reap ends what the exited process left running: `serve-web` runs the server a first request
	// starts as a child that outlives it.
	Reap()
}

// Editor is the environment's web editor, `code serve-web`, which the worker runs from the pod's
// start in every environment and supervises for the pod's life, restarting it on exit. It listens on
// a Unix socket with VS Code's own connection token off, and never on a TCP port: the worker publishes
// it on the pod's address through its gate (newEditorGate), which admits only the environment's
// editor token. It is not a setup step and never gates /readyz.
//
// Each run reads the token, or makes it, then binds the gate, then starts the editor, and closes the
// gate once the editor has exited, so `running` holds only while both stand. The supervisor sends the
// editor no HTTP request: any request to a fresh `serve-web` starts the server's download, so
// `running` means its socket accepted a connection, which downloads nothing.
type Editor struct {
	cfg *config.Config

	mu     sync.Mutex
	status contracts.EditorStatus
	// token is the environment's editor token as the last run read or made it; empty until then.
	token string

	// seams (overridable in tests)
	spawn         func(args, env []string) (editorProc, error)
	listen        func() (net.Listener, error)
	sleep         func(ctx context.Context, d time.Duration) bool
	probeInterval time.Duration

	// statusSignal is the worker-status freshness poke (status-changed) fired from inside set(), so
	// every transition pokes the controller. It defaults to a no-op; main.go wires the shared closure
	// via SetStatusSignal.
	statusSignal func()
}

// NewEditor builds an Editor for the given config wired to the production seams.
func NewEditor(cfg *config.Config) *Editor {
	e := &Editor{
		cfg:           cfg,
		status:        contracts.EditorStatus{State: contracts.EditorStateStarting},
		sleep:         sleepUntil,
		probeInterval: editorProbeInterval,
		statusSignal:  func() {},
	}
	e.spawn = e.osSpawn
	e.listen = e.listenGate
	return e
}

// SetStatusSignal wires the shared status-changed freshness closure (called once from main.go after
// NewEditor). In-package tests set the field directly.
func (e *Editor) SetStatusSignal(signal func()) {
	e.statusSignal = signal
}

// Status returns the current editor status under the lock.
func (e *Editor) Status() contracts.EditorStatus {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.status
}

// Token returns the environment's editor token, false until a run has read or made it.
func (e *Editor) Token() (string, bool) {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.token, e.token != ""
}

func (e *Editor) set(status contracts.EditorStatus) {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.status = status
	// Fire the poke AFTER the status is set, under e.mu, so a re-reading controller always observes
	// the just-set transition.
	e.statusSignal()
}

// Run supervises the editor for the pod's life: it starts it, and restarts it with backoff whenever
// it exits or fails to start. It returns when ctx is cancelled.
func (e *Editor) Run(ctx context.Context) {
	backoff := editorRestartBackoffMin
	for {
		reachedRunning, err := e.runOnce(ctx)
		if ctx.Err() != nil {
			return
		}
		if err != nil {
			slog.Error("editor failed to start", "error", err)
		} else {
			slog.Warn("editor exited; restarting")
		}
		e.set(contracts.EditorStatus{State: contracts.EditorStateFailed})
		if reachedRunning {
			backoff = editorRestartBackoffMin
		}
		if !e.sleep(ctx, backoff) {
			return
		}
		backoff = min(backoff*2, editorRestartBackoffMax)
	}
}

// runOnce runs one editor to completion behind its gate, reporting whether its socket ever answered
// — the signal that resets the restart backoff. A token that cannot be read or made, or a gate that
// cannot bind, starts no editor.
func (e *Editor) runOnce(ctx context.Context) (bool, error) {
	token, err := ensureEditorToken(e.cfg.EditorTokenPath())
	if err != nil {
		return false, fmt.Errorf("the editor's token: %w", err)
	}
	e.mu.Lock()
	e.token = token
	e.mu.Unlock()

	socket := e.cfg.EditorSocket
	ln, err := e.listen()
	if err != nil {
		return false, fmt.Errorf("the editor's gate: %w", err)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	gate := newEditorGateServer(token, socket, editorGateHeaderTimeout)
	go func() {
		if err := gate.Serve(ln); !errors.Is(err, http.ErrServerClosed) {
			slog.Error("the editor's gate stopped serving", "error", err)
		}
	}()
	// Close the listener here too, not only through Serve, so the port is free before the next run
	// binds it.
	defer func() {
		_ = gate.Close()
		_ = ln.Close()
	}()

	// `serve-web` will not listen over a socket file an earlier run left, even with nothing holding
	// it, and the folder outlives both the editor's exits and a restart of the dev container.
	if err := os.Remove(socket); err != nil && !errors.Is(err, os.ErrNotExist) {
		return false, err
	}
	openFlag, opens := editorLaunch(e.cfg)
	slog.Info("starting the editor", "socket", socket, "opens", opens)
	proc, err := e.spawn(editorArgs(socket, editorBasePathPrefix+e.cfg.Env.EnvId, openFlag, opens), cliEnv(e.cfg))
	if err != nil {
		return false, err
	}
	e.set(contracts.EditorStatus{State: contracts.EditorStateStarting})
	go logEditorOutput(proc.Output())

	reachedRunning := e.awaitAnswer(ctx, proc, socket)
	if reachedRunning {
		slog.Info("the editor's gate is serving", "port", port)
		e.set(contracts.EditorStatus{State: contracts.EditorStateRunning, Opens: &opens, Port: &port})
	}
	<-proc.Done()
	proc.Reap()
	return reachedRunning, nil
}

// awaitAnswer tries the socket until it accepts a connection, reporting false when the process
// exits or ctx is cancelled first. The connection is closed with nothing sent.
func (e *Editor) awaitAnswer(ctx context.Context, proc editorProc, socket string) bool {
	ticker := time.NewTicker(e.probeInterval)
	defer ticker.Stop()
	for {
		if conn, err := net.DialTimeout("unix", socket, editorProbeTimeout); err == nil {
			_ = conn.Close()
			return true
		}
		select {
		case <-ctx.Done():
			return false
		case <-proc.Done():
			return false
		case <-ticker.C:
		}
	}
}

// logEditorOutput drains the editor's output into the worker log until it closes.
func logEditorOutput(out io.Reader) {
	reader := bufio.NewReader(out)
	for {
		raw, err := reader.ReadString('\n')
		if line := strings.TrimRight(raw, " \t\r\n"); line != "" {
			slog.Info("editor output", "line", line)
		}
		if err != nil {
			return
		}
	}
}

// editorLaunch applies the tunnel deep link's rule (deepLinkPath) as a path on disk: the one
// .code-workspace file at the launch folder's top level opens as a workspace, and a folder holding
// none, or two or more, opens as the folder. It returns the `serve-web` flag and the path, which is
// also what a Remote-SSH window opens.
func editorLaunch(cfg *config.Config) (flag, path string) {
	dir := cfg.LaunchCwd()
	if ws := singleWorkspaceFile(dir); ws != "" {
		return "--default-workspace", filepath.Join(dir, ws)
	}
	return "--default-folder", dir
}

// editorArgs builds the `code serve-web` argv: the socket and no connection token of VS Code's own,
// the base path, the licence accepted, telemetry off, and what a frame that names nothing opens. No
// --server-data-dir, so the server keeps its data in ~/.vscode-server beside Remote-SSH's, and no
// --cli-data-dir: the CLI data dir rides the environment. Pure, so the flags are unit-tested
// directly.
func editorArgs(socket, basePath, openFlag, opens string) []string {
	return []string{
		"serve-web",
		"--socket-path", socket,
		"--without-connection-token",
		"--accept-server-license-terms",
		"--server-base-path", basePath,
		"--disable-telemetry",
		openFlag, opens,
	}
}

// osEditorProc adapts an *exec.Cmd started in a process group of its own to editorProc.
type osEditorProc struct {
	pgid int
	out  io.Reader
	done chan struct{}
}

func (p *osEditorProc) Output() io.Reader     { return p.out }
func (p *osEditorProc) Done() <-chan struct{} { return p.done }

// Reap signals the exited editor's process group, where the server it started still runs: SIGTERM,
// then SIGKILL for whatever is still there after editorReapGrace. A group with nothing left in it
// answers the first signal with ESRCH, and that is the end of it.
func (p *osEditorProc) Reap() {
	if syscall.Kill(-p.pgid, syscall.SIGTERM) != nil {
		return
	}
	deadline := time.Now().Add(editorReapGrace)
	for time.Now().Before(deadline) {
		if syscall.Kill(-p.pgid, 0) != nil {
			return
		}
		time.Sleep(100 * time.Millisecond)
	}
	_ = syscall.Kill(-p.pgid, syscall.SIGKILL)
}

// listenGate binds the gate's port on every address of the pod.
func (e *Editor) listenGate() (net.Listener, error) {
	return net.Listen("tcp", fmt.Sprintf("0.0.0.0:%d", e.cfg.EditorGatePort))
}

func (e *Editor) osSpawn(args, env []string) (editorProc, error) {
	return startProcessGroup(editorBinary, args, env)
}

// startProcessGroup starts name in a process group of its own, so Reap reaches the children it
// leaves behind. Wait closes the parent's pipe end when the process exits, which ends the output
// reader even if a child still holds the write end.
func startProcessGroup(name string, args, env []string) (*osEditorProc, error) {
	cmd := exec.Command(name, args...)
	cmd.Env = env
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	out, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	cmd.Stderr = cmd.Stdout
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	p := &osEditorProc{pgid: cmd.Process.Pid, out: out, done: make(chan struct{})}
	go func() {
		_ = cmd.Wait()
		close(p.done)
	}()
	return p, nil
}

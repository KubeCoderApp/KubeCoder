package cexec

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/sys/unix"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/execsock"
)

// The transport is ours end to end now — an in-process daemon over a unix socket, no cluster and no
// API server — so it is covered for REAL rather than faked (the module's faking policy: fake only
// what we do not control). These tests drive Run with the PRODUCTION transport underneath: the
// socket, the descriptor passing, the native cwd/environment and the status round-trip are all the
// real thing. Most of them substitute pipedTransport for attachExec, which changes only which
// descriptors the caller passes; the stdin-decision tests below drive attachExec ITSELF, since the
// descriptors it picks are what they exist to prove.

// daemonOn starts a real exec daemon on a socket in the test's own temp dir and returns the path.
func daemonOn(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "exec.sock")
	srv, err := execsock.Listen(path)
	if err != nil {
		t.Fatalf("Listen(%s): %v", path, err)
	}
	served := make(chan error, 1)
	go func() { served <- srv.Serve() }()
	t.Cleanup(func() {
		if err := srv.Close(); err != nil {
			t.Errorf("Close: %v", err)
		}
		if err := <-served; err != nil {
			t.Errorf("Serve: %v", err)
		}
	})
	return path
}

// pipedTransport is runOverSocket with the test's pipes standing in for this process's own stdio.
type pipedTransport struct {
	stdin          string
	stdout, stderr strings.Builder
}

// exec is the Exec seam: it feeds the command its stdin, drains both streams while it runs, and
// returns the status the daemon reported.
func (p *pipedTransport) exec(t *testing.T) func(ExecPlan) (execsock.Status, error) {
	return func(plan ExecPlan) (execsock.Status, error) {
		inR, inW, err := os.Pipe()
		if err != nil {
			t.Fatalf("pipe: %v", err)
		}
		outR, outW, err := os.Pipe()
		if err != nil {
			t.Fatalf("pipe: %v", err)
		}
		errR, errW, err := os.Pipe()
		if err != nil {
			t.Fatalf("pipe: %v", err)
		}

		go func() {
			_, _ = io.WriteString(inW, p.stdin)
			_ = inW.Close()
		}()
		var wg sync.WaitGroup
		wg.Add(2)
		go func() { defer wg.Done(); _, _ = io.Copy(&p.stdout, outR) }()
		go func() { defer wg.Done(); _, _ = io.Copy(&p.stderr, errR) }()

		st, runErr := runOverSocket(plan, inR, outW, errW)

		_ = inR.Close()
		_ = outW.Close()
		_ = errW.Close()
		wg.Wait()
		_ = outR.Close()
		_ = errR.Close()
		return st, runErr
	}
}

// realDeps wires Run onto a real daemon: the target is reachable through the socket and declares
// skip-parity so the REAL preflight probe (also a real round-trip over the same socket) stays quiet
// about the sandbox's own passwd/HOME shape. Pwd/Home default to a real temp dir rather
// than an assumed-to-exist absolute path, so a caller that forgets to override them still gets a
// directory the exec daemon can actually chdir into; callers that need a specific (or deliberately
// missing) directory still set d.Pwd/d.Home themselves afterward.
func realDeps(t *testing.T, socket string, exec func(ExecPlan) (execsock.Status, error)) (Deps, *strings.Builder) {
	t.Helper()
	var errb strings.Builder
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatalf("EvalSymlinks: %v", err)
	}
	return Deps{
		Stdin:          strings.NewReader(""),
		Out:            io.Discard,
		Err:            &errb,
		Term:           func() TermState { return TermState{} },
		Env:            map[string]string{},
		Pwd:            dir,
		Home:           dir,
		Activation:     activation(map[string]activationEntry{"tool": {ExecSocket: socket, SkipParityChecks: true}}),
		EnvConfigLoads: func() bool { return true },
		Probe:          probeExec,
		Exec:           exec,
	}, &errb
}

// The whole round-trip, for real: the command runs in the sibling container, its stdout and stderr
// stay separate streams (the client's own descriptors reach the child), the mirrored environment and
// the mirrored cwd arrive natively, and the remote exit code comes back verbatim.
func TestRunOverARealDaemon(t *testing.T) {
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatalf("EvalSymlinks: %v", err)
	}

	tr := &pipedTransport{}
	d, errb := realDeps(t, daemonOn(t), tr.exec(t))
	d.Pwd, d.Home = dir, dir
	d.Env = map[string]string{"CEXEC_MIRRORED": "crossed", "PATH": "/denied"}

	code := Run(d, []string{"tool", "sh", "-c", `pwd; echo "$CEXEC_MIRRORED"; echo to-stderr 1>&2; exit 7`})
	if code != 7 {
		t.Fatalf("Run = %d, want the remote exit code 7 verbatim (stderr %q)", code, errb.String())
	}
	if want := dir + "\ncrossed\n"; tr.stdout.String() != want {
		t.Errorf("stdout = %q, want %q — the cwd and the mirror applied natively", tr.stdout.String(), want)
	}
	if tr.stderr.String() != "to-stderr\n" {
		t.Errorf("stderr = %q, want the remote stderr on its OWN stream", tr.stderr.String())
	}
}

// The caller's own stdin descriptor reaches the child, and end-of-input propagates: `cat` returns
// only once every copy of the write end is gone.
func TestRunPipesStdinToTheRemoteCommand(t *testing.T) {
	tr := &pipedTransport{stdin: "piped in\n"}
	d, errb := realDeps(t, daemonOn(t), tr.exec(t))

	if code := Run(d, []string{"tool", "cat"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	if tr.stdout.String() != "piped in\n" {
		t.Errorf("stdout = %q, want the piped input back", tr.stdout.String())
	}
}

// The ruling, end to end: a working directory that does not exist in the target keeps the exit class
// it had when the cwd travelled as a `cd '<t>' && …` clause — a remote command failure, NOT cexec's
// setup family. The isolated build tool reaches this case, having no home stack to fall back to.
func TestRunMissingWorkingDirectoryIsNotASetupError(t *testing.T) {
	tr := &pipedTransport{}
	d, errb := realDeps(t, daemonOn(t), tr.exec(t))
	d.Pwd = filepath.Join(t.TempDir(), "not-there")
	d.Home = d.Pwd

	code := Run(d, []string{"tool", "true"})
	if code != exitStart {
		t.Fatalf("Run = %d, want %d — a missing cwd must not be re-classed as a cexec setup error", code, exitStart)
	}
	if code == exitSetup || code == exitTransport {
		t.Fatalf("Run = %d, want the remote-command-failure class", code)
	}
	// The kernel blames a failed chdir on the executable, so cexec names the directory it asked for
	// — otherwise a missing cwd reads as a missing shell.
	if !strings.Contains(errb.String(), "not-there") || !strings.Contains(errb.String(), "tool") {
		t.Errorf("stderr = %q, want it to name the container and the working directory", errb.String())
	}
}

// shrinkDialRetry sets the dial retry window for the rest of the test.
func shrinkDialRetry(t *testing.T, window time.Duration) {
	t.Helper()
	prev := dialRetryWindow
	dialRetryWindow = window
	t.Cleanup(func() { dialRetryWindow = prev })
}

// A socket nothing ever serves is a TRANSPORT failure once the probe's retry window and then the
// command's own are spent: 125, with the line that distinguishes it from a remote command that
// happened to exit 125, still carrying the dial's own error.
func TestRunUnservedSocketIsATransportFailure(t *testing.T) {
	const window = 200 * time.Millisecond
	shrinkDialRetry(t, window)
	tr := &pipedTransport{}
	d, errb := realDeps(t, filepath.Join(t.TempDir(), "nobody-home.sock"), tr.exec(t))

	began := time.Now()
	if code := Run(d, []string{"tool", "true"}); code != exitTransport {
		t.Fatalf("Run = %d, want %d", code, exitTransport)
	}
	if took := time.Since(began); took < 2*window {
		t.Errorf("Run failed after %s, want no sooner than two %s retry windows, the probe's and the command's", took, window)
	}
	if !strings.Contains(errb.String(), "could not reach the") || !strings.Contains(errb.String(), "kc env describe") {
		t.Errorf("stderr = %q, want the transport distinguisher line, framed as an environment fault", errb.String())
	}
	if strings.Contains(errb.String(), "was lost") {
		t.Errorf("stderr = %q, a tool never reached must not read as a connection lost under a running command", errb.String())
	}
	if !strings.Contains(errb.String(), "connect: no such file or directory") {
		t.Errorf("stderr = %q, want the dial's own error in the transport line", errb.String())
	}
}

// daemonArgv0 is the invocation name TestMain serves the exec daemon under.
const daemonArgv0 = "cexecd"

// daemonProcess starts a real exec daemon as a process of its own, this test binary under the
// daemon's invocation name, and returns its socket and a kill. The kill is SIGKILL: the daemon ends
// with no reply sent, which is what a client sees when a tool container's foreground process is
// killed under it.
func daemonProcess(t *testing.T) (socket string, kill func()) {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("Executable: %v", err)
	}
	socket = filepath.Join(t.TempDir(), "exec.sock")
	cmd := &exec.Cmd{Path: exe, Args: []string{daemonArgv0, socket}}
	if err := cmd.Start(); err != nil {
		t.Fatalf("starting the exec daemon process: %v", err)
	}
	var once sync.Once
	kill = func() {
		once.Do(func() {
			_ = cmd.Process.Kill()
			_ = cmd.Wait()
		})
	}
	t.Cleanup(kill)

	// The dial retry window is sized for a sidecar, not for a race-built test binary starting under a
	// loaded suite, so the fixture hands back a socket that already answers.
	deadline := time.Now().Add(terminalBound)
	for {
		c, err := net.Dial("unix", socket)
		if err == nil {
			_ = c.Close()
			return socket, kill
		}
		if time.Now().After(deadline) {
			t.Fatalf("the exec daemon process did not serve %s within %s: %v", socket, terminalBound, err)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// runningCommandGroup waits for the command under test to write its pid to pidFile and returns the
// process group it runs in. The group is the command's own, the daemon having started it as a
// group leader, and the returned kill takes the whole group.
func runningCommandGroup(t *testing.T, pidFile string) (killGroup func()) {
	t.Helper()
	deadline := time.Now().Add(terminalBound)
	for {
		raw, _ := os.ReadFile(pidFile)
		if pid, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && strings.HasSuffix(string(raw), "\n") {
			pgid, err := unix.Getpgid(pid)
			if err != nil {
				t.Fatalf("Getpgid(%d): %v", pid, err)
			}
			if pgid == unix.Getpgrp() {
				t.Fatalf("the command under test runs in go test's own process group %d", pgid)
			}
			killGroup = func() { _ = unix.Kill(-pgid, unix.SIGKILL) }
			t.Cleanup(killGroup)
			return killGroup
		}
		if time.Now().After(deadline) {
			t.Fatalf("the command under test did not write its pid to %s within %s", pidFile, terminalBound)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// assertConnectionLostLine holds stderr to the lost-connection line: cexec's own, naming the loss as
// abrupt and `kc env describe` as where to look, with no restart advice and no never-reached wording.
func assertConnectionLostLine(t *testing.T, stderr string) {
	t.Helper()
	for _, want := range []string{"cexec: the connection to the tool tool container was lost while the command was running", "abrupt", "needs looking into", "`kc env describe`"} {
		if !strings.Contains(stderr, want) {
			t.Errorf("stderr = %q, want it to contain %q", stderr, want)
		}
	}
	for _, unwanted := range []string{"kc env restart", "could not reach"} {
		if strings.Contains(stderr, unwanted) {
			t.Errorf("stderr = %q, must not contain %q", stderr, unwanted)
		}
	}
}

// Slice 253 R1, on the real transport: the daemon is killed under a running command, the way a tool
// container's foreground process goes when the container is killed, and cexec reads that off the
// socket alone as a connection lost after the command started. 125, its own line, no restart advice.
func TestRunDaemonKilledUnderARunningCommandIsAConnectionLost(t *testing.T) {
	socket, killDaemon := daemonProcess(t)
	tr := &pipedTransport{}
	d, errb := realDeps(t, socket, tr.exec(t))
	pidFile := filepath.Join(t.TempDir(), "command.pid")

	code := make(chan int, 1)
	go func() { code <- Run(d, []string{"tool", "sh", "-c", "echo $$ > " + pidFile + "; exec sleep 300"}) }()
	killCommand := runningCommandGroup(t, pidFile)

	killDaemon()
	// The command outlives a daemon that died without killing it and holds the caller's streams
	// open; in a pod the container's kill takes both.
	killCommand()

	select {
	case got := <-code:
		if got != exitTransport {
			t.Fatalf("Run = %d, want %d (stderr %q)", got, exitTransport, errb.String())
		}
	case <-time.After(terminalBound):
		t.Fatalf("Run did not return within %s of the daemon being killed", terminalBound)
	}
	assertConnectionLostLine(t, errb.String())
}

// daemonAfter starts a real exec daemon on path once delay has passed, the way a sidecar's daemon
// binds some time after a statement may already be dialling it.
func daemonAfter(t *testing.T, path string, delay time.Duration) {
	t.Helper()
	bound := make(chan *execsock.Server, 1)
	served := make(chan error, 1)
	timer := time.AfterFunc(delay, func() {
		srv, err := execsock.Listen(path)
		if err != nil {
			t.Errorf("Listen(%s): %v", path, err)
			bound <- nil
			return
		}
		bound <- srv
		served <- srv.Serve()
	})
	t.Cleanup(func() {
		if !timer.Stop() {
			if srv := <-bound; srv != nil {
				if err := srv.Close(); err != nil {
					t.Errorf("Close: %v", err)
				}
				if err := <-served; err != nil {
					t.Errorf("Serve: %v", err)
				}
			}
		}
	})
}

// staleSocket leaves a socket file at path that nothing listens on — what a previous container's
// daemon leaves in the volume — so a dial there is refused rather than missing.
func staleSocket(t *testing.T, path string) {
	t.Helper()
	ln, err := net.Listen("unix", path)
	if err != nil {
		t.Fatalf("Listen(%s): %v", path, err)
	}
	ln.(*net.UnixListener).SetUnlinkOnClose(false)
	if err := ln.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}
}

// A sidecar whose daemon starts serving partway through the retry window serves the command, and the
// preflight probe — whose own dial rides out the same wait — runs rather than warning, whether the
// socket was missing or refusing when cexec first dialled it.
func TestRunRidesOutASidecarNotYetServing(t *testing.T) {
	const delay = 500 * time.Millisecond
	for _, tc := range []struct {
		name  string
		setup func(t *testing.T, path string)
	}{
		{"missing", func(*testing.T, string) {}},
		{"refusing", staleSocket},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "exec.sock")
			tc.setup(t, path)
			daemonAfter(t, path, delay)
			tr := &pipedTransport{}
			d, errb := realDeps(t, path, tr.exec(t))

			began := time.Now()
			if code := Run(d, []string{"tool", "echo", "served"}); code != 0 {
				t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
			}
			if took := time.Since(began); took < delay {
				t.Errorf("Run returned after %s, before the daemon bound at %s", took, delay)
			}
			if tr.stdout.String() != "served\n" {
				t.Errorf("stdout = %q, want the command's output", tr.stdout.String())
			}
			if strings.Contains(errb.String(), "preflight probe could not run") {
				t.Errorf("stderr = %q, want no preflight warning for a socket that bound within the window", errb.String())
			}
		})
	}
}

// The command's own dial rides out the same wait: a sidecar that binds only once the probe's window
// is spent still serves the command, after the probe's warning.
func TestRunCommandDialRidesOutASidecarThePreflightGaveUpOn(t *testing.T) {
	const window = time.Second
	shrinkDialRetry(t, window)
	path := filepath.Join(t.TempDir(), "exec.sock")
	daemonAfter(t, path, window+window/2)
	tr := &pipedTransport{}
	d, errb := realDeps(t, path, tr.exec(t))

	if code := Run(d, []string{"tool", "echo", "served"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	if tr.stdout.String() != "served\n" {
		t.Errorf("stdout = %q, want the command's output", tr.stdout.String())
	}
	if !strings.Contains(errb.String(), "preflight probe could not run") {
		t.Errorf("stderr = %q, want the probe's warning — the socket bound after the probe's window", errb.String())
	}
}

// The retry honours the context it is given: a cancelled caller stops the wait long before the
// window, with the dial's own error.
func TestDialExecSocketHonoursItsContext(t *testing.T) {
	shrinkDialRetry(t, time.Minute)
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()

	began := time.Now()
	_, err := dialExecSocket(ctx, filepath.Join(t.TempDir(), "nobody-home.sock"))
	if !errors.Is(err, unix.ENOENT) {
		t.Fatalf("dialExecSocket err = %v, want the dial's ENOENT", err)
	}
	if took := time.Since(began); took > 10*time.Second {
		t.Errorf("dialExecSocket returned after %s, want the cancelled context to end the wait", took)
	}
}

// A dial that fails for any other reason than a missing or refusing socket is not retried.
func TestDialExecSocketOtherErrorsFailAtOnce(t *testing.T) {
	shrinkDialRetry(t, time.Minute)
	// Longer than a unix socket address can hold, so the dial fails before it reaches any socket.
	path := filepath.Join(t.TempDir(), strings.Repeat("x", 200))

	began := time.Now()
	_, err := dialExecSocket(context.Background(), path)
	if err == nil || errors.Is(err, unix.ENOENT) || errors.Is(err, unix.ECONNREFUSED) {
		t.Fatalf("dialExecSocket err = %v, want a dial error that is neither missing nor refusing", err)
	}
	if took := time.Since(began); took > 10*time.Second {
		t.Errorf("dialExecSocket returned after %s, want an unretried failure", took)
	}
}

// The probe runs under preflightTimeout, dial included, so the window has to leave it room to run
// once the socket binds.
func TestDialRetryWindowFitsInsidePreflightTimeout(t *testing.T) {
	if dialRetryWindow >= preflightTimeout {
		t.Errorf("dialRetryWindow = %s, want it shorter than preflightTimeout (%s)", dialRetryWindow, preflightTimeout)
	}
}

// swapStdio points THIS process's stdin, stdout and stderr at the given files for the rest of the
// test. The production seams read those three globals directly — which descriptors reach the child,
// and which terminal raw mode and the resize land on, are the behaviour under test — so a test caller
// has to own them. No test in this package runs in parallel, so nothing else is reading them
// meanwhile.
func swapStdio(t *testing.T, in, out, errf *os.File) {
	t.Helper()
	old := [3]*os.File{os.Stdin, os.Stdout, os.Stderr}
	t.Cleanup(func() { os.Stdin, os.Stdout, os.Stderr = old[0], old[1], old[2] })
	os.Stdin, os.Stdout, os.Stderr = in, out, errf
}

// callerStdio is that swap onto pipes: the read end the non-terminal seam may hand the child, and the
// two output streams it must keep separate.
type callerStdio struct {
	// in is the read end the child inherits when the plan attaches stdin; the test reads it back
	// afterwards to see whether the bytes were consumed.
	in             *os.File
	outW, errW     *os.File
	stdout, stderr strings.Builder
	drained        sync.WaitGroup
	once           sync.Once
}

func redirectStdio(t *testing.T, stdin string) *callerStdio {
	t.Helper()
	inR, inW, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}
	outR, outW, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}
	errR, errW, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}

	c := &callerStdio{in: inR, outW: outW, errW: errW}
	c.drained.Add(2)
	go func() { defer c.drained.Done(); _, _ = io.Copy(&c.stdout, outR) }()
	go func() { defer c.drained.Done(); _, _ = io.Copy(&c.stderr, errR) }()
	go func() {
		_, _ = io.WriteString(inW, stdin)
		_ = inW.Close()
	}()

	swapStdio(t, inR, outW, errW)
	t.Cleanup(func() {
		c.finish()
		_ = outR.Close()
		_ = errR.Close()
		_ = inR.Close()
	})
	return c
}

// finish closes this process's copies of the write ends and waits for both copies, so the buffers
// hold everything the child wrote before the assertions read them.
func (c *callerStdio) finish() {
	c.once.Do(func() {
		_ = c.outW.Close()
		_ = c.errW.Close()
		c.drained.Wait()
	})
}

// The PRODUCTION Exec seam (NewDeps wires exactly this one), end to end over a real daemon: the
// caller's OWN stdin, stdout and stderr descriptors reach the child, which is what keeps the two
// output streams separate and what makes `cexec tool cat < file` read the file.
func TestAttachExecHandsTheCallersOwnDescriptorsToTheChild(t *testing.T) {
	stdio := redirectStdio(t, "piped in\n")
	d, errb := realDeps(t, daemonOn(t), attachExec)

	code := Run(d, []string{"tool", "sh", "-c", `cat; echo to-stderr 1>&2`})
	stdio.finish()

	if code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	if stdio.stdout.String() != "piped in\n" {
		t.Errorf("stdout = %q, want the caller's own stdin back through the child", stdio.stdout.String())
	}
	if stdio.stderr.String() != "to-stderr\n" {
		t.Errorf("stderr = %q, want the remote stderr on the caller's OWN stderr", stdio.stderr.String())
	}
}

// The other half of the same decision, and the direction an inversion breaks silently: the -s form
// has already consumed the caller's stdin into the script body, so the child gets /dev/null — not
// the descriptor the caller is still holding. `readlink` names the child's fd 0 outright, so this
// asserts what stdin IS rather than only that nothing arrived on it.
func TestAttachExecGivesAScriptInvocationDevNull(t *testing.T) {
	const held = "must not reach the child\n"
	stdio := redirectStdio(t, held)
	d, errb := realDeps(t, daemonOn(t), attachExec)
	d.Stdin = strings.NewReader("cat; readlink /proc/self/fd/0")

	code := Run(d, []string{"tool", "-s"})
	stdio.finish()

	if code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	if stdio.stdout.String() != "/dev/null\n" {
		t.Errorf("stdout = %q, want %q — the script's own stdin is /dev/null, so `cat` reads nothing",
			stdio.stdout.String(), "/dev/null\n")
	}
	// And the caller's stdin still holds every byte it was given: the child never had it to read.
	left, err := io.ReadAll(stdio.in)
	if err != nil {
		t.Fatalf("reading back the caller's stdin: %v", err)
	}
	if string(left) != held {
		t.Errorf("the caller's stdin holds %q, want %q — the child must not have consumed it", string(left), held)
	}
}

// The preflight probe rides the same socket as the real command: a real round-trip whose stdout is
// captured for the pure interpreter, with its HOME an ordinary request variable rather than an
// export clause.
func TestProbeExecCapturesStdoutOverTheSocket(t *testing.T) {
	home := t.TempDir()
	out, err := probeExec(context.Background(), ProbeRequest{
		Socket:  daemonOn(t),
		Command: []string{"sh", "-lc", probeBody("")},
		Env:     []string{"HOME=" + home},
	})
	if err != nil {
		t.Fatalf("probeExec: %v", err)
	}
	res := parseProbe(out)
	if !res.homeChecked || !res.homeOK {
		t.Errorf("probe output %q reported home = (checked %v, ok %v), want the request's writable HOME to pass",
			out, res.homeChecked, res.homeOK)
	}
	if res.wrapperChecked {
		t.Errorf("probe output %q carries a wrapper verdict, but none was declared", out)
	}
}

// probeWedgeBound bounds the two waits in the deadline test — the wedged command starting, and its
// process group dying once the session closes. Both are immediate in practice; the bound exists so a
// regression fails as an assertion here instead of hanging until go test reaps the binary.
const probeWedgeBound = 30 * time.Second

// A wedged probe cannot outlive the bound that catches it: the deadline returns an error to the
// advisory path AND the probe's process group is killed. The death is OBSERVED rather than inferred
// — the wedged command holds a fifo's write end open for its whole life (the shell opens fd 3 and
// the `sleep` it execs inherits it), so the read end reaching end-of-file is the process group
// going away, and a probe that survives fails as an assertion at the bound below rather than
// wedging the test binary until go test's own timeout reaps it.
func TestProbeExecDeadlineKillsTheProbe(t *testing.T) {
	fifo := filepath.Join(t.TempDir(), "probe-alive")
	if err := unix.Mkfifo(fifo, 0o600); err != nil {
		t.Fatalf("Mkfifo(%s): %v", fifo, err)
	}
	socket := daemonOn(t)

	// The command reports its own pid over the fifo and then holds the write end open for the rest of
	// its life. Reading that line is the handshake that says it really started — opening a fifo for
	// reading blocks until a writer opens it, so nothing polls and nothing sleeps.
	type started struct {
		f   *os.File
		br  *bufio.Reader
		pid int
		err error
	}
	up := make(chan started, 1)
	go func() {
		f, err := os.OpenFile(fifo, os.O_RDONLY, 0)
		if err != nil {
			up <- started{err: err}
			return
		}
		br := bufio.NewReader(f)
		line, err := br.ReadString('\n')
		if err != nil {
			up <- started{f: f, err: err}
			return
		}
		pid, err := strconv.Atoi(strings.TrimSpace(line))
		up <- started{f: f, br: br, pid: pid, err: err}
	}()

	ctx, cancel := context.WithCancel(context.Background())
	probed := make(chan error, 1)
	go func() {
		_, err := probeExec(ctx, ProbeRequest{
			Socket:  socket,
			Command: []string{"sh", "-c", "exec 3>" + fifo + "; echo $$ >&3; sleep 300"},
		})
		probed <- err
	}()

	var wedged started
	select {
	case wedged = <-up:
		if wedged.err != nil {
			t.Fatalf("reading the wedged command's pid over the fifo: %v", wedged.err)
		}
	case err := <-probed:
		t.Fatalf("probeExec returned (%v) before its command reported in — the wedge never started", err)
	case <-time.After(probeWedgeBound):
		t.Fatalf("the wedged command never reported in over the fifo within %s", probeWedgeBound)
	}
	// The daemon made it a group leader, so this reaps the whole group. It fires only when the
	// assertion below fails: a failing run must not leave a live `sleep 300` behind, nor park the
	// daemon's own shutdown behind it for five minutes and swallow the failure with it.
	killed := false
	t.Cleanup(func() {
		if !killed {
			_ = unix.Kill(-wedged.pid, unix.SIGKILL)
		}
		_ = wedged.f.Close()
	})

	cancel()
	if err := <-probed; err == nil {
		t.Fatal("probeExec err = nil, want the deadline error")
	}

	dead := make(chan error, 1)
	go func() {
		_, err := io.ReadAll(wedged.br)
		dead <- err
	}()
	select {
	case err := <-dead:
		if err != nil {
			t.Fatalf("reading the wedged command's fifo: %v", err)
		}
		killed = true
	case <-time.After(probeWedgeBound):
		t.Fatalf("the wedged command still held its fifo open %s after the deadline — closing the session must kill its process group", probeWedgeBound)
	}
}

// --- the assembled `bash -lc` body against a REAL login shell ---
//
// These drive Run over the real transport onto a real `bash -lc`, so the body assembleBody produces
// is re-parsed by the shell it is written for rather than only compared as a string. Quoting and
// heredoc grammar are the class of bug a string comparison cannot catch: an expectation and the
// builder can agree on a body no shell reads the way either of them meant.

// D214, against a real login shell: an argument carrying a space, a single quote, shell
// metacharacters and a `$VAR` reference is re-parsed back into ONE literal argv word — no
// re-splitting, no expansion. `printf %s` echoes its argument, so what lands on stdout IS the argv
// word the remote command received.
func TestRealShellArgvRoundTrip(t *testing.T) {
	const hostile = `a b'c && rm $(id) $HOME`

	tr := &pipedTransport{}
	d, errb := realDeps(t, daemonOn(t), tr.exec(t))

	if code := Run(d, []string{"tool", "printf", "%s", hostile}); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	if tr.stdout.String() != hostile {
		t.Errorf("stdout = %q, want the hostile argument as ONE literal argv word: %q", tr.stdout.String(), hostile)
	}
}

// The -s form's body is the script VERBATIM, and a real login shell runs it as such: multiple lines,
// the request's working directory in place before the first one.
func TestRealShellScriptForm(t *testing.T) {
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatalf("EvalSymlinks: %v", err)
	}

	tr := &pipedTransport{}
	d, errb := realDeps(t, daemonOn(t), tr.exec(t))
	d.Pwd, d.Home = dir, dir
	d.Stdin = strings.NewReader("echo S_LINE_OK pwd=$(pwd)\necho SECOND_LINE\n")

	if code := Run(d, []string{"tool", "-s"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	if want := "S_LINE_OK pwd=" + dir + "\nSECOND_LINE\n"; tr.stdout.String() != want {
		t.Errorf("stdout = %q, want %q", tr.stdout.String(), want)
	}
}

// The wrapper + -s heredoc form, run for real: the wrapper executes first, then the inner
// non-login `bash -s` reads the quoted heredoc and runs the script. The single-quoted heredoc is
// what keeps the script verbatim — the `$(id)` below would otherwise be expanded on the way in.
func TestRealShellWrapperScriptForm(t *testing.T) {
	wrapper := filepath.Join(t.TempDir(), "wrap.sh")
	if err := os.WriteFile(wrapper, []byte("#!/bin/sh\necho WRAP_PRE\nexec \"$@\"\n"), 0o755); err != nil {
		t.Fatalf("writing the wrapper: %v", err)
	}

	socket := daemonOn(t)
	tr := &pipedTransport{}
	d, errb := realDeps(t, socket, tr.exec(t))
	d.Activation = activation(map[string]activationEntry{
		"tool": {ExecSocket: socket, SkipParityChecks: true, ActivationWrapper: []string{wrapper}},
	})
	d.Stdin = strings.NewReader("echo HEREDOC_OK '$(id)'\n")

	if code := Run(d, []string{"tool", "-s"}); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	if want := "WRAP_PRE\nHEREDOC_OK $(id)\n"; tr.stdout.String() != want {
		t.Errorf("stdout = %q, want %q — the wrapper first, then the verbatim heredoc script", tr.stdout.String(), want)
	}
}

// `-lc` is load-bearing, and this is the half no string comparison can reach: the login profile is
// sourced OVER the natively-applied environment, so the PATH the profile establishes resolves the
// command and a name the profile assigns beats the mirror's value for it. That ordering is the
// outcome PATH's place on the mirror's denylist exists for — the tool image's own login-shell PATH
// must win. The staged .profile RESETS PATH first (mirroring a Debian /etc/profile) and then
// prepends the stub's directory, which is on no ambient PATH, so the stub is resolvable ONLY
// through the profile.
func TestRealShellLoginProfileWinsOverTheNativeEnvironment(t *testing.T) {
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatalf("EvalSymlinks: %v", err)
	}
	binDir := t.TempDir()
	stub := "#!/bin/sh\necho \"STUB_OK layer=$CEXEC_LAYER mirrored=$CEXEC_MIRRORED\"\n"
	if err := os.WriteFile(filepath.Join(binDir, "stub-tool"), []byte(stub), 0o755); err != nil {
		t.Fatalf("writing the stub tool: %v", err)
	}
	// binDir is single-quoted so a TMPDIR carrying a space or a metacharacter cannot misparse the
	// line; $PATH stays outside the quotes so it still expands.
	profile := "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\nexport PATH\n" +
		"PATH='" + binDir + "':$PATH\nexport PATH\n" +
		"CEXEC_LAYER=profile\nexport CEXEC_LAYER\n"
	if err := os.WriteFile(filepath.Join(home, ".profile"), []byte(profile), 0o644); err != nil {
		t.Fatalf("writing .profile: %v", err)
	}

	tr := &pipedTransport{}
	d, errb := realDeps(t, daemonOn(t), tr.exec(t))
	d.Pwd, d.Home = home, home
	// HOME points the login shell at the staged profile. CEXEC_LAYER is the contested name — the
	// profile assigns it too — and CEXEC_MIRRORED is the uncontested one the profile never mentions.
	d.Env = map[string]string{"HOME": home, "CEXEC_LAYER": "mirror", "CEXEC_MIRRORED": "crossed"}

	if code := Run(d, []string{"tool", "stub-tool"}); code != 0 {
		t.Fatalf("Run = %d, want 0 — the profile's PATH must resolve the command (stderr %q)", code, errb.String())
	}
	if want := "STUB_OK layer=profile mirrored=crossed\n"; tr.stdout.String() != want {
		t.Errorf("stdout = %q, want %q — the profile wins the name it assigns, the mirror keeps the rest", tr.stdout.String(), want)
	}
}

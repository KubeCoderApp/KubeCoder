package cexec

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
	"golang.org/x/term"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/execsock"
)

// DefaultToolActivationJSON is the controller-projected activation file's default path (D117), used
// when KUBECODER_TOOL_ACTIVATION_JSON is unset — mirroring how config.Load defaults KUBECODER_ENV_JSON.
const DefaultToolActivationJSON = "/etc/kubecoder/tool-activation.json"

// NewDeps wires the PRODUCTION seams — the transport and the local terminal (A6). Everything that
// needs a real socket, a real descriptor or a real terminal lives here: the exec-socket round-trip,
// the pty master copy, local raw-mode (term.MakeRaw/Restore) and the SIGWINCH→TIOCSWINSZ resize. The
// decision logic in cexec.go + grammar.go is what the unit tests cover; the transport itself is
// exercised against a REAL in-process daemon (seams_test.go) — it needs no cluster, so nothing here
// is validation-only except the paths that touch this process's own terminal.
func NewDeps() Deps {
	return Deps{
		Stdin:          os.Stdin,
		Out:            os.Stdout,
		Err:            os.Stderr,
		Term:           detectTerm,
		Env:            environMap(),
		Pwd:            getwd(),
		Home:           os.Getenv("HOME"),
		RuntimeDir:     fmt.Sprintf("/run/user/%d", os.Getuid()),
		Activation:     readActivation,
		EnvConfigLoads: envConfigLoads,
		Probe:          probeExec,
		Exec:           attachExec,
	}
}

// readActivation is the production Activation seam: it reads the controller-projected activation file
// (KUBECODER_TOOL_ACTIVATION_JSON, default DefaultToolActivationJSON) and returns (bytes,true) on a
// successful read or (nil,false) on ANY read error. The bytes are parsed by the pure parseActivation;
// a present-but-malformed (incl. empty) file surfaces as a setup error there, not here.
func readActivation() ([]byte, bool) {
	path := os.Getenv("KUBECODER_TOOL_ACTIVATION_JSON")
	if path == "" {
		path = DefaultToolActivationJSON
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, false
	}
	return b, true
}

// envConfigLoads is the production EnvConfigLoads seam: it reports whether this env's config loads
// through the worker's own loader — the same config.Load the lifecycle CLI resolves its env id
// through, so a false here is exactly the state in which `kc env restart` answers `cannot load env
// config` and cexec must not advise it.
func envConfigLoads() bool {
	_, err := config.Load(config.Environ())
	return err == nil
}

// detectTerm reports whether the local stdin AND stdout are TTYs (the WK-03 default needs both —
// the sessioncli isTTY idiom checks stdin only).
func detectTerm() TermState {
	return TermState{
		StdinTTY:  term.IsTerminal(int(os.Stdin.Fd())),
		StdoutTTY: term.IsTerminal(int(os.Stdout.Fd())),
	}
}

// environMap snapshots the process environment as a map for the env mirror (forwardEnv filters it
// against the denylist; this is the injected source the pure function never reads directly — A6).
func environMap() map[string]string {
	pairs := os.Environ()
	m := make(map[string]string, len(pairs))
	for _, p := range pairs {
		for i := 0; i < len(p); i++ {
			if p[i] == '=' {
				m[p[:i]] = p[i+1:]
				break
			}
		}
	}
	return m
}

// getwd returns the working directory, or empty (which the cwd-mirror logic treats as a dev-only
// path → home fallback) if it cannot be read.
func getwd() string {
	wd, err := os.Getwd()
	if err != nil {
		return ""
	}
	return wd
}

// attachExec is the production Exec seam: it runs the plan over the target container's exec socket.
// Without a terminal the caller's OWN stdin, stdout and stderr descriptors are handed to the remote
// child, so the kernel moves the bytes and the two streams stay separate; the `-s` form consumed
// stdin into the body already, so it passes /dev/null — the same observable as the unattached stdin
// the retired transport left.
func attachExec(plan ExecPlan) (execsock.Status, error) {
	if plan.TTY {
		return attachTerminal(plan)
	}
	stdin := os.Stdin
	if !plan.Stdin {
		null, err := os.OpenFile(os.DevNull, os.O_RDONLY, 0)
		if err != nil {
			return execsock.Status{}, err
		}
		defer func() { _ = null.Close() }()
		stdin = null
	}
	return runOverSocket(plan, stdin, os.Stdout, os.Stderr)
}

// runOverSocket starts the plan's command on the target's exec socket with the given stdio files and
// waits for its final status. It is the whole non-terminal transport, which is why it takes its
// descriptors as parameters: a test can hand it real pipes and drive the real daemon.
//
// Closing the session on the way out is what tells the daemon to kill the command's process group —
// a no-op once Wait has returned, and the disconnect-kill on any earlier return.
func runOverSocket(plan ExecPlan, stdin, stdout, stderr *os.File) (execsock.Status, error) {
	sess, err := startWhenServing(context.Background(), plan.Socket, execsock.Command{
		Argv:    plan.Command,
		Dir:     plan.Dir,
		Env:     plan.Env,
		Sandbox: plan.Sandbox,
		Stdin:   stdin,
		Stdout:  stdout,
		Stderr:  stderr,
	})
	if err != nil {
		return execsock.Status{}, err
	}
	defer func() { _ = sess.Close() }()
	return waitStarted(sess)
}

// waitStarted waits for a started command's final status. A session exists only once the daemon has
// answered `started`, so a failure here is a connection lost under a running command, and is marked
// as one.
func waitStarted(sess *execsock.Session) (execsock.Status, error) {
	st, err := sess.Wait()
	if err != nil {
		return execsock.Status{}, &ConnectionLost{Err: err}
	}
	return st, nil
}

// terminalDrainBound caps the wait for the output copy once the command has exited. Everything the
// command wrote is in the pty's buffer by then, so the copy reaches end-of-file the moment the last
// slave descriptor closes — microseconds, unless the command left a descendant holding the terminal.
// Nothing reaps such a survivor: the hangup the kernel sends when the session leader exits is
// ignorable, deliberately so (that is what `nohup` asks for), and it is ignored wholesale whenever
// cexec itself runs under a parent that ignored SIGHUP — a nohup'd CI step, for one.
const terminalDrainBound = 2 * time.Second

// attachTerminal runs an interactive command: the daemon opens the pty and hands back its MASTER, so
// the child sees a real terminal (stderr merged onto it, as a remote pty merged it before) while
// this side owns the local terminal — raw mode with a restore on every path (V15), the byte copy in
// both directions, and a resize that is now a LOCAL ioctl on the master rather than a channel on the
// socket.
func attachTerminal(plan ExecPlan) (execsock.Status, error) {
	rows, cols := terminalSize()
	sess, err := startWhenServing(context.Background(), plan.Socket, execsock.Command{
		Argv:    plan.Command,
		Dir:     plan.Dir,
		Env:     plan.Env,
		Sandbox: plan.Sandbox,
		TTY:     true,
		Rows:    rows,
		Cols:    cols,
	})
	if err != nil {
		return execsock.Status{}, err
	}
	defer func() { _ = sess.Close() }()
	master := sess.PTY()

	// V15 local raw mode: RESTORE on ALL exit paths. The Restore defer is registered ONLY after a
	// successful MakeRaw — a failed MakeRaw captured no prior state, so it registers no restore and
	// proceeds without raw (fidelity degraded, not fatal).
	//
	// The deferred restore covers only RETURNS. Go runs no defers when an unhandled signal kills the
	// process, so a SIGINT/SIGTERM/SIGHUP arriving mid-session would otherwise leave the terminal raw
	// and the remote command running. The signal guard closes that gap: on the first such signal it
	// restores the terminal, closes the session — which is what kills the remote process group — and
	// exits 128+N, the same restore-on-signal behaviour `kubectl exec -it` provides (A7 stays LOCAL:
	// the signal is NOT forwarded to the remote process). A sync.Once makes the signal-path and the
	// deferred-return-path cleanups idempotent.
	fd := int(os.Stdin.Fd())
	if oldState, rawErr := term.MakeRaw(fd); rawErr != nil {
		fmt.Fprintln(os.Stderr, "cexec: could not set raw mode (terminal fidelity degraded):", rawErr)
	} else {
		restore := func() { _ = term.Restore(fd, oldState) }
		defer restore()

		var once sync.Once
		cleanup := func() { once.Do(func() { restore(); _ = sess.Close() }) }

		sigCh := make(chan os.Signal, 1)
		signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
		defer signal.Stop(sigCh)
		done := make(chan struct{})
		defer close(done)
		go watchTerminatingSignal(sigCh, done, cleanup, func(sig os.Signal) {
			os.Exit(signalExitCode(sig))
		})
	}

	winch := make(chan os.Signal, 1)
	signal.Notify(winch, syscall.SIGWINCH)
	defer signal.Stop(winch)
	// The resize loop touches the pty master on every signal, so it must be OVER before the deferred
	// session close takes that master away — a loop still running then would be sizing a descriptor the
	// session has closed, and whatever has since been opened onto its number. This defer is registered
	// after the one that closes the session, so it runs first.
	stopResize, resized := make(chan struct{}), make(chan struct{})
	defer func() { close(stopResize); <-resized }()
	go func() {
		defer close(resized)
		for {
			select {
			case <-winch:
				if r, c := terminalSize(); r > 0 {
					_ = unix.IoctlSetWinsize(int(master.Fd()), unix.TIOCSWINSZ, &unix.Winsize{Row: r, Col: c})
				}
			case <-stopResize:
				return
			}
		}
	}()

	go func() { _, _ = io.Copy(master, os.Stdin) }()
	drained := make(chan struct{})
	go func() {
		defer close(drained)
		// The pty master reports EIO rather than a clean end-of-file once the last slave is gone, so
		// the copy takes whatever arrives and stops on the first error.
		_, _ = io.Copy(os.Stdout, master)
	}()

	st, waitErr := waitStarted(sess)
	// The child is gone, so the copy above drains what the pty still holds and then ends once the last
	// slave closes. Waiting for it is what keeps a command's last line from being lost; the bound is
	// what keeps a descendant that outlived the command from parking cexec for as long as it lives. A
	// terminal command's contract is its OWN lifetime, the same as the non-terminal path's, which hands
	// the child the caller's descriptors and returns when the command exits.
	select {
	case <-drained:
	case <-time.After(terminalDrainBound):
	}
	return st, waitErr
}

// terminalSize reads the local stdout terminal dimensions, or (0,0) if they cannot be read.
func terminalSize() (rows, cols uint16) {
	w, h, err := term.GetSize(int(os.Stdout.Fd()))
	if err != nil {
		return 0, 0
	}
	return uint16(h), uint16(w)
}

// signalExitCode maps a terminating signal to the conventional 128+N shell exit code (the code a
// POSIX shell reports for a command killed by signal N). cexec uses os.Exit(128+N) on the
// signal-induced path rather than re-raising the default handler so the deterministic mapping (and
// the guaranteed prior terminal-restore + session close) hold without rearming a now-restored
// terminal to a fatal default handler. A non-syscall.Signal (never produced by signal.Notify here)
// falls back to the bare 128 base.
func signalExitCode(sig os.Signal) int {
	if s, ok := sig.(syscall.Signal); ok {
		return 128 + int(s)
	}
	return 128
}

// dialRetryWindow bounds how long one dial waits for a sidecar's exec socket to come up: a sidecar is
// a native sidecar with no startup probe, so a statement can reach its socket before the daemon has
// bound it (missing) or while a previous container's socket file is still there (refusing). It is
// shorter than preflightTimeout, so a socket that binds within the window still leaves the probe,
// which runs under that bound, time to finish. Vars, not consts, so a test can shrink them.
var (
	dialRetryWindow   = 3 * time.Second
	dialRetryInterval = 100 * time.Millisecond
)

// dialExecSocket dials the exec socket at path, retrying while the socket is missing or refusing
// connections until dialRetryWindow or ctx ends, and then returns the last dial error. Any other dial
// error returns at once.
func dialExecSocket(ctx context.Context, path string) (*net.UnixConn, error) {
	ctx, cancel := context.WithTimeout(ctx, dialRetryWindow)
	defer cancel()
	for {
		c, err := net.Dial("unix", path)
		if err == nil {
			return c.(*net.UnixConn), nil
		}
		if !errors.Is(err, syscall.ENOENT) && !errors.Is(err, syscall.ECONNREFUSED) {
			return nil, err
		}
		select {
		case <-ctx.Done():
			return nil, err
		case <-time.After(dialRetryInterval):
		}
	}
}

// startWhenServing is execsock.Start over dialExecSocket: every dial cexec makes rides out a sidecar
// that is not serving yet.
func startWhenServing(ctx context.Context, path string, cmd execsock.Command) (*execsock.Session, error) {
	conn, err := dialExecSocket(ctx, path)
	if err != nil {
		return nil, err
	}
	return execsock.StartOn(conn, cmd)
}

// probeExec is the production Probe seam: the on-connect preflight round-trip (WK-04) over the same
// exec socket as the real command, non-TTY with no stdin, its stdout captured into a buffer the pure
// parseProbe reads. It enters NONE of attachTerminal's raw-mode / signal / resize machinery. A
// non-nil error — a refusal, a transport failure, or the caller's deadline — is advisory (preflight
// warns + proceeds).
func probeExec(ctx context.Context, req ProbeRequest) (string, error) {
	null, err := os.OpenFile(os.DevNull, os.O_RDWR, 0)
	if err != nil {
		return "", err
	}
	defer func() { _ = null.Close() }()
	stdoutR, stdoutW, err := os.Pipe()
	if err != nil {
		return "", err
	}
	defer func() { _ = stdoutR.Close() }()

	sess, startErr := startWhenServing(ctx, req.Socket, execsock.Command{
		Argv:   req.Command,
		Env:    req.Env,
		Stdin:  null,
		Stdout: stdoutW,
		Stderr: null,
	})
	// The daemon holds the child's copy; this one must go or the read below never sees end-of-input.
	_ = stdoutW.Close()
	if startErr != nil {
		return "", startErr
	}
	defer func() { _ = sess.Close() }()

	captured := make(chan string, 1)
	go func() {
		out, _ := io.ReadAll(stdoutR)
		captured <- string(out)
	}()

	waited := make(chan error, 1)
	go func() {
		_, err := sess.Wait()
		waited <- err
	}()

	select {
	case <-ctx.Done():
		// Closing the session kills the probe's process group, so a wedged probe cannot outlive the
		// bound that caught it.
		return "", ctx.Err()
	case err := <-waited:
		if err != nil {
			return "", err
		}
		return <-captured, nil
	}
}

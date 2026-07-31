package cexec

import (
	"context"
	"io"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/execsock"
)

// The transport is ours end to end now — an in-process daemon over a unix socket, no cluster and no
// API server — so it is covered for REAL rather than faked (the module's faking policy: fake only
// what we do not control). These tests drive Run with the PRODUCTION transport underneath: the only
// thing swapped for attachExec is which descriptors the caller passes, so the socket, the descriptor
// passing, the native cwd/environment and the status round-trip are all the real thing.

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

// realDeps wires Run onto a real daemon: the target is reachable through the socket, runs `sh`, and
// declares skip-parity so the REAL preflight probe (also a real round-trip over the same socket)
// stays quiet about the sandbox's own passwd/HOME shape. Pwd/Home default to a real temp dir rather
// than an assumed-to-exist absolute path, so a caller that forgets to override them still gets a
// directory the exec daemon can actually chdir into; callers that need a specific (or deliberately
// missing) directory still set d.Pwd/d.Home themselves afterward.
func realDeps(t *testing.T, socket string, tr *pipedTransport) (Deps, *strings.Builder) {
	t.Helper()
	var errb strings.Builder
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatalf("EvalSymlinks: %v", err)
	}
	return Deps{
		Stdin:      strings.NewReader(""),
		Out:        io.Discard,
		Err:        &errb,
		Term:       func() TermState { return TermState{} },
		Env:        map[string]string{},
		Pwd:        dir,
		Home:       dir,
		Activation: activation(map[string]activationEntry{"tool": {ExecSocket: socket, Shell: "sh", SkipParityChecks: true}}),
		Probe:      probeExec,
		Exec:       tr.exec(t),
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
	d, errb := realDeps(t, daemonOn(t), tr)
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
	d, errb := realDeps(t, daemonOn(t), tr)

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
	d, errb := realDeps(t, daemonOn(t), tr)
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

// A socket nothing is listening on is a TRANSPORT failure: 125, with the line that distinguishes it
// from a remote command that happened to exit 125.
func TestRunUnservedSocketIsATransportFailure(t *testing.T) {
	tr := &pipedTransport{}
	d, errb := realDeps(t, filepath.Join(t.TempDir(), "nobody-home.sock"), tr)

	if code := Run(d, []string{"tool", "true"}); code != exitTransport {
		t.Fatalf("Run = %d, want %d", code, exitTransport)
	}
	if !strings.Contains(errb.String(), "exec socket transport failed") {
		t.Errorf("stderr = %q, want the transport distinguisher line", errb.String())
	}
}

// The preflight probe rides the same socket as the real command: a real round-trip whose stdout is
// captured for the pure interpreter, with its HOME an ordinary request variable rather than an
// export clause.
func TestProbeExecCapturesStdoutOverTheSocket(t *testing.T) {
	home := t.TempDir()
	out, err := probeExec(context.Background(), ProbeRequest{
		Container: "tool",
		Socket:    daemonOn(t),
		Command:   []string{"sh", "-lc", probeBody("")},
		Env:       []string{"HOME=" + home},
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

// A wedged probe cannot outlive the bound that catches it: the deadline returns an error to the
// advisory path AND the probe's process group is killed, which the pipe it held reaching
// end-of-file is the proof of.
func TestProbeExecDeadlineKillsTheProbe(t *testing.T) {
	marker := filepath.Join(t.TempDir(), "probe-ran-on")

	ctx, cancel := context.WithCancel(context.Background())
	go cancel()
	_, err := probeExec(ctx, ProbeRequest{
		Container: "tool",
		Socket:    daemonOn(t),
		Command:   []string{"sh", "-c", "sleep 300; touch " + marker},
	})
	if err == nil {
		t.Fatal("probeExec err = nil, want the deadline error")
	}
	if _, statErr := os.Stat(marker); statErr == nil {
		t.Error("the probe ran past its deadline — the wedged command must be killed with the session")
	}
}

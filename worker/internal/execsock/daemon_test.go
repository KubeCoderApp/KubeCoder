package execsock

import (
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// The daemon is exercised against a REAL socket, in-process: a real listener, real descriptor
// passing, real pty allocation and real child processes. Nothing here is faked — the module's
// real-implementation policy applies, and every one of these behaviours (descriptor passing, pty
// allocation, exit-status fidelity, kill-on-disconnect) is reachable with no cluster.

// newDaemon starts an exec daemon on a socket in the test's own temp dir and returns the path.
func newDaemon(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "exec.sock")
	srv, err := Listen(path)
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

// devNull opens /dev/null for the tests that pass a stdin they never write to.
func devNull(t *testing.T) *os.File {
	t.Helper()
	f, err := os.OpenFile(os.DevNull, os.O_RDWR, 0)
	if err != nil {
		t.Fatalf("open %s: %v", os.DevNull, err)
	}
	t.Cleanup(func() { _ = f.Close() })
	return f
}

// result is one command's captured streams and final status.
type result struct {
	stdout string
	stderr string
	status Status
}

// run starts cmd on the daemon at path with real pipes standing in for the caller's own stdio,
// feeds it stdin, drains both streams and waits for the final status. The parent's copies of the
// child's ends are closed right after Start — exactly as the daemon must close its own — so a
// retained duplicate anywhere would show up as a drain that never ends.
func run(t *testing.T, path string, cmd Command, stdin string) result {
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
	cmd.Stdin, cmd.Stdout, cmd.Stderr = inR, outW, errW

	sess, startErr := Start(path, cmd)
	_ = inR.Close()
	_ = outW.Close()
	_ = errW.Close()
	if startErr != nil {
		_ = inW.Close()
		_ = outR.Close()
		_ = errR.Close()
		t.Fatalf("Start: %v", startErr)
	}

	go func() {
		_, _ = io.WriteString(inW, stdin)
		_ = inW.Close()
	}()

	var wg sync.WaitGroup
	var out, errOut []byte
	wg.Add(2)
	go func() { defer wg.Done(); out, _ = io.ReadAll(outR) }()
	go func() { defer wg.Done(); errOut, _ = io.ReadAll(errR) }()

	st, err := sess.Wait()
	if err != nil {
		t.Fatalf("Wait: %v", err)
	}
	wg.Wait()
	_ = outR.Close()
	_ = errR.Close()
	if err := sess.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}
	return result{stdout: string(out), stderr: string(errOut), status: st}
}

// shell runs a shell body through the daemon. cexec assembles `bash -lc <body>`; the tests use
// `-c` so a login profile cannot colour what is being asserted.
func shell(t *testing.T, path, body string) result {
	t.Helper()
	return run(t, path, Command{Argv: []string{"sh", "-c", body}}, "")
}

// Stdout and stderr are separate streams end to end: the client's own two descriptors reach the
// child untouched, so nothing merges them (the merge happens only on a terminal).
func TestStdoutAndStderrStaySeparateStreams(t *testing.T) {
	got := shell(t, newDaemon(t), "echo to-stdout; echo to-stderr 1>&2")
	if got.stdout != "to-stdout\n" {
		t.Errorf("stdout = %q, want %q", got.stdout, "to-stdout\n")
	}
	if got.stderr != "to-stderr\n" {
		t.Errorf("stderr = %q, want %q", got.stderr, "to-stderr\n")
	}
	if got.status != (Status{}) {
		t.Errorf("status = %+v, want a clean exit", got.status)
	}
}

// Exit-status fidelity is a contract: a non-zero exit reaches the caller verbatim, which is what
// makes `cexec tool false` exit 1.
func TestExitCodeIsReportedVerbatim(t *testing.T) {
	sock := newDaemon(t)
	for _, want := range []int{0, 1, 7, 127} {
		got := shell(t, sock, "exit "+strconv.Itoa(want))
		if got.status != (Status{Code: want}) {
			t.Errorf("`exit %d` reported %+v, want Code %d", want, got.status, want)
		}
	}
}

// A signal-killed command reports the signal rather than an exit code, so the caller can report it
// the way a shell does.
func TestSignalKilledCommandReportsItsSignal(t *testing.T) {
	got := shell(t, newDaemon(t), "kill -TERM $$")
	if !got.status.Signaled || got.status.Signal != 15 {
		t.Errorf("status = %+v, want Signaled with signal 15", got.status)
	}
}

// The child's stdin IS the client's descriptor, and the daemon keeps no duplicate of it: `cat`
// returns only when it sees end-of-input, which it can only do once every copy of the write end is
// gone. A daemon retaining its own copy would hang here.
func TestStdinIsTheClientsOwnDescriptorAndEndsWithIt(t *testing.T) {
	got := run(t, newDaemon(t), Command{Argv: []string{"cat"}}, "piped in\n")
	if got.stdout != "piped in\n" {
		t.Errorf("stdout = %q, want the piped input back", got.stdout)
	}
	if got.status != (Status{}) {
		t.Errorf("status = %+v, want a clean exit", got.status)
	}
}

// The request's variables LAYER over the daemon's own container environment: a name the container
// sets and the request does not survives, a name both set takes the request's value, and a name only
// the request sets is added.
func TestRequestEnvironmentLayersOverTheContainerEnvironment(t *testing.T) {
	t.Setenv("EXECSOCK_CONTAINER_ONLY", "from-container")
	t.Setenv("EXECSOCK_BOTH", "from-container")

	got := run(t, newDaemon(t), Command{
		Argv: []string{"sh", "-c", `echo "$EXECSOCK_CONTAINER_ONLY|$EXECSOCK_BOTH|$EXECSOCK_REQUEST_ONLY"`},
		Env:  []string{"EXECSOCK_BOTH=from-request", "EXECSOCK_REQUEST_ONLY=from-request"},
	}, "")

	want := "from-container|from-request|from-request\n"
	if got.stdout != want {
		t.Errorf("stdout = %q, want %q", got.stdout, want)
	}
}

// The container's own PATH is what resolves the command, because the request never carries one:
// PATH is denylisted from the mirror precisely so the tool image's value wins. A daemon that handed
// the child only the request's variables would leave `cexec frontend npm run build` with nothing to
// resolve npm against. The daemon's own bin directory leads that value; everything behind it is the
// container's, entry for entry.
func TestContainerPathSurvivesARequestThatCarriesNone(t *testing.T) {
	dir := withBinDir(t)
	got := run(t, newDaemon(t), Command{
		Argv: []string{"sh", "-c", `echo "$PATH"`},
		Env:  []string{"EXECSOCK_UNRELATED=x"},
	}, "")
	want := dir + string(os.PathListSeparator) + os.Getenv("PATH")
	if strings.TrimRight(got.stdout, "\n") != want {
		t.Errorf("child PATH = %q, want %q", strings.TrimRight(got.stdout, "\n"), want)
	}
}

// R1: a command the daemon starts resolves the worker's own CLI names by name, so `cexec` works from
// inside a tool sidecar exactly as it does from the dev container. The seam stands in for
// /opt/kubecoder/bin, and the stand-in binary is found through PATH alone — the request names it
// bare and carries no PATH of its own.
func TestSpawnedCommandResolvesTheDaemonsOwnBinDirectoryByName(t *testing.T) {
	dir := withBinDir(t)
	if err := os.WriteFile(filepath.Join(dir, "cexec"), []byte("#!/bin/sh\necho served-by-the-bin-directory\n"), 0o755); err != nil {
		t.Fatalf("write the stand-in cexec: %v", err)
	}

	got := run(t, newDaemon(t), Command{Argv: []string{"sh", "-c", "cexec"}}, "")

	if want := "served-by-the-bin-directory\n"; got.stdout != want {
		t.Errorf("stdout = %q, want %q (stderr %q)", got.stdout, want, got.stderr)
	}
}

// withBinDir points the daemon's own-executable seam at a directory the test owns, so what a
// spawned command's PATH leads with is a real directory the test can put a binary in. It returns
// that directory.
func withBinDir(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	prev := executable
	executable = func() (string, error) { return filepath.Join(dir, "worker"), nil }
	t.Cleanup(func() { executable = prev })
	return dir
}

// The working directory is applied natively — no `cd` clause in shell text.
func TestWorkingDirectoryIsAppliedNatively(t *testing.T) {
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatalf("EvalSymlinks: %v", err)
	}
	got := run(t, newDaemon(t), Command{Argv: []string{"pwd"}, Dir: dir}, "")
	if strings.TrimRight(got.stdout, "\n") != dir {
		t.Errorf("cwd = %q, want %q", strings.TrimRight(got.stdout, "\n"), dir)
	}
}

// A working directory that does not exist in the target is a START failure, not a setup one: under
// the old transport it failed inside the remote shell as an ordinary command failure, and the class
// has to survive the swap. The isolated build tool reaches this case, because it has no home stack
// for the cwd mirror to fall back to.
func TestMissingWorkingDirectoryIsAStartFailure(t *testing.T) {
	stdin := devNull(t)
	_, err := Start(newDaemon(t), Command{
		Argv:   []string{"pwd"},
		Dir:    filepath.Join(t.TempDir(), "not-there"),
		Stdin:  stdin,
		Stdout: stdin,
		Stderr: stdin,
	})
	assertFailure(t, err, FailStart)
}

// An executable the container cannot resolve is a start failure too.
func TestUnresolvableExecutableIsAStartFailure(t *testing.T) {
	stdin := devNull(t)
	_, err := Start(newDaemon(t), Command{
		Argv:   []string{"execsock-no-such-command"},
		Stdin:  stdin,
		Stdout: stdin,
		Stderr: stdin,
	})
	assertFailure(t, err, FailStart)
}

// A request the daemon cannot accept is a SETUP failure — the class distinct from a command that
// failed to start.
func TestMalformedRequestIsASetupFailure(t *testing.T) {
	sock := newDaemon(t)
	cases := []struct {
		name string
		cmd  Command
	}{
		{"no command", Command{Argv: nil}},
		{"environment entry with no value", Command{Argv: []string{"true"}, Env: []string{"NOT_A_PAIR"}}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			stdin := devNull(t)
			c.cmd.Stdin, c.cmd.Stdout, c.cmd.Stderr = stdin, stdin, stdin
			_, err := Start(sock, c.cmd)
			assertFailure(t, err, FailSetup)
		})
	}
}

// The descriptor count is fixed by the terminal flag and enforced: three without a terminal, none
// with one. This is the daemon's own guard, so the requests are written straight onto the socket.
func TestDescriptorCountIsEnforced(t *testing.T) {
	sock := newDaemon(t)
	cases := []struct {
		name string
		req  Request
		fds  int
	}{
		{"no terminal, no descriptors", Request{Argv: []string{"true"}}, 0},
		{"no terminal, too few descriptors", Request{Argv: []string{"true"}}, 2},
		{"terminal, descriptors passed anyway", Request{Argv: []string{"true"}, TTY: true}, 3},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			conn := dial(t, sock)
			null := devNull(t)
			fds := make([]int, c.fds)
			for i := range fds {
				fds[i] = int(null.Fd())
			}
			if err := writeFrame(conn, c.req, fds); err != nil {
				t.Fatalf("writeFrame: %v", err)
			}
			var rep Reply
			got, err := readFrame(conn, &rep)
			closeFDs(got)
			if err != nil {
				t.Fatalf("readFrame: %v", err)
			}
			if rep.Kind != ReplyFailed || rep.Reason != FailSetup {
				t.Errorf("reply = %+v, want a %s failure", rep, FailSetup)
			}
		})
	}
}

// With a terminal the daemon opens the pty pair itself, gives the child the slave as its controlling
// terminal — a real tty on all three streams, stderr merged onto it — applies the requested size,
// and passes the MASTER back to the client. No stdio descriptor travels in the request.
func TestTerminalCommandGetsARealTerminalAndTheClientGetsTheMaster(t *testing.T) {
	sess, err := Start(newDaemon(t), Command{
		Argv: []string{"sh", "-c", `if [ -t 0 ] && [ -t 1 ] && [ -t 2 ]; then echo istty; fi; stty size`},
		TTY:  true,
		Rows: 24,
		Cols: 80,
	})
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	master := sess.PTY()
	if master == nil {
		t.Fatal("a terminal command got no pty master back")
	}

	// The pty master reports EIO rather than a clean EOF once the last slave is gone, so the read
	// loop takes whatever arrives and stops on the first error.
	var got []byte
	buf := make([]byte, 4096)
	for {
		n, err := master.Read(buf)
		got = append(got, buf[:n]...)
		if err != nil {
			break
		}
	}
	out := strings.ReplaceAll(string(got), "\r\n", "\n")

	st, err := sess.Wait()
	if err != nil {
		t.Fatalf("Wait: %v", err)
	}
	if err := sess.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}
	if !strings.Contains(out, "istty") {
		t.Errorf("child output %q does not show a terminal on all three streams", out)
	}
	if !strings.Contains(out, "24 80") {
		t.Errorf("child output %q does not carry the requested 24x80 terminal size", out)
	}
	if st != (Status{}) {
		t.Errorf("status = %+v, want a clean exit", st)
	}
}

// The client disconnecting ends the command, and it ends the whole PROCESS GROUP: the shell forks
// `sleep` and waits on it, so killing only the shell would leave the sleep holding the pipe's write
// end open. The read end reaching end-of-file is the proof that no descendant survived — and the
// `echo` after the sleep proves nothing ran on past the kill.
func TestClientDisconnectKillsTheCommandsProcessGroup(t *testing.T) {
	outR, outW, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}
	defer func() { _ = outR.Close() }()

	stdin := devNull(t)
	sess, err := Start(newDaemon(t), Command{
		Argv:   []string{"sh", "-c", "sleep 300; echo survived"},
		Stdin:  stdin,
		Stdout: outW,
		Stderr: outW,
	})
	_ = outW.Close()
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if err := sess.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}

	if err := outR.SetReadDeadline(time.Now().Add(30 * time.Second)); err != nil {
		t.Fatalf("SetReadDeadline: %v", err)
	}
	buf := make([]byte, 64)
	n, err := outR.Read(buf)
	if !errors.Is(err, io.EOF) {
		t.Fatalf("read after disconnect = (%d, %v), want end-of-file — a descendant of the killed "+
			"command still holds the write end", n, err)
	}
	if n != 0 {
		t.Errorf("read %q after disconnect, want nothing to have run past the kill", buf[:n])
	}
}

// Two commands on one daemon are two goroutines in one process sharing an fd table — the axis this
// transport introduces, where pods/exec gave each `cexec` its own kubelet exec. Every session is
// started before any is let go (each child blocks in `cat` until its OWN stdin closes), so the daemon
// forks each child while every other session's descriptors are in flight. A stream reaching
// end-of-file is the proof no other session retained a copy of it — the failure this catches is the
// quiet one, a client that hangs with no error and no log — and the distinct exit codes prove each
// status went back to its own client.
func TestConcurrentSessionsKeepTheirStreamsAndStatusesApart(t *testing.T) {
	sock := newDaemon(t)
	const sessions = 8

	type live struct {
		in, out *os.File
		sess    *Session
	}
	all := make([]live, 0, sessions)
	for i := 0; i < sessions; i++ {
		inR, inW, err := os.Pipe()
		if err != nil {
			t.Fatalf("pipe: %v", err)
		}
		outR, outW, err := os.Pipe()
		if err != nil {
			t.Fatalf("pipe: %v", err)
		}
		sess, err := Start(sock, Command{
			Argv:   []string{"sh", "-c", fmt.Sprintf("cat; echo done-%d; exit %d", i, i+1)},
			Stdin:  inR,
			Stdout: outW,
			Stderr: outW,
		})
		_ = inR.Close()
		_ = outW.Close()
		if err != nil {
			t.Fatalf("Start session %d: %v", i, err)
		}
		if err := outR.SetReadDeadline(time.Now().Add(30 * time.Second)); err != nil {
			t.Fatalf("SetReadDeadline: %v", err)
		}
		all = append(all, live{in: inW, out: outR, sess: sess})
	}

	for i, s := range all {
		go func(i int, in *os.File) {
			_, _ = io.WriteString(in, fmt.Sprintf("line-%d\n", i))
			_ = in.Close()
		}(i, s.in)
	}

	for i, s := range all {
		out, err := io.ReadAll(s.out)
		if err != nil {
			t.Fatalf("session %d never reached end-of-file (%v): its stdout is still held somewhere", i, err)
		}
		_ = s.out.Close()
		st, err := s.sess.Wait()
		if err != nil {
			t.Fatalf("session %d Wait: %v", i, err)
		}
		if err := s.sess.Close(); err != nil {
			t.Fatalf("session %d Close: %v", i, err)
		}
		if want := fmt.Sprintf("line-%d\ndone-%d\n", i, i); string(out) != want {
			t.Errorf("session %d read %q, want %q", i, out, want)
		}
		if want := (Status{Code: i + 1}); st != want {
			t.Errorf("session %d status = %+v, want %+v", i, st, want)
		}
	}
}

// The daemon's log is the one place the mirrored environment becomes observable outside the command:
// the request carries the whole mirror, tokens included, and this is the first daemon in the product
// that ever holds it. Neither a mirrored value nor the command body — an arbitrary script under
// `cexec -s` — may reach the tool container's log.
func TestDaemonLogCarriesNeitherTheEnvironmentNorTheCommandBody(t *testing.T) {
	records := captureSlog(t)

	const secret = "execsock-sentinel-token"
	const body = "execsock-sentinel-body"
	got := run(t, newDaemon(t), Command{
		Argv: []string{"sh", "-c", "echo " + body},
		Env:  []string{"GH_TOKEN=" + secret},
	}, "")
	if got.stdout != body+"\n" {
		t.Fatalf("stdout = %q, want the command to have run", got.stdout)
	}

	logged := records.String()
	if !strings.Contains(logged, "exec command started") {
		t.Fatalf("the daemon said nothing about the command it ran: %q", logged)
	}
	for _, unwanted := range []string{secret, body} {
		if strings.Contains(logged, unwanted) {
			t.Errorf("the daemon's log carries %q:\n%s", unwanted, logged)
		}
	}
}

// captureSlog points the process default logger at a buffer for one test. The daemon logs from the
// goroutine serving the connection, so the buffer is guarded.
func captureSlog(t *testing.T) *syncBuffer {
	t.Helper()
	buf := &syncBuffer{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return buf
}

type syncBuffer struct {
	mu sync.Mutex
	b  strings.Builder
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.Write(p)
}

func (s *syncBuffer) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.String()
}

// A daemon that outlives one client goes back to accepting connections.
func TestDaemonServesTheNextClientAfterOneEnds(t *testing.T) {
	sock := newDaemon(t)
	for _, want := range []string{"first\n", "second\n"} {
		got := shell(t, sock, "echo "+strings.TrimSuffix(want, "\n"))
		if got.stdout != want {
			t.Errorf("stdout = %q, want %q", got.stdout, want)
		}
	}
}

// A container restart meets its own socket file, left behind in a volume that outlives it, so
// binding is unlink-then-bind rather than a failure.
func TestListenClaimsAStaleSocketPath(t *testing.T) {
	path := filepath.Join(t.TempDir(), "exec.sock")
	if err := os.WriteFile(path, []byte("stale"), 0o600); err != nil {
		t.Fatalf("seed stale socket: %v", err)
	}
	srv, err := Listen(path)
	if err != nil {
		t.Fatalf("Listen over a stale path: %v", err)
	}
	if err := srv.Close(); err != nil {
		t.Errorf("Close: %v", err)
	}
}

// Connecting to a unix socket needs write permission on it, and the isolated build tool's daemon
// runs as root against a uid-1000 client — so the mode is set explicitly after the bind instead of
// inherited from the umask.
func TestSocketIsConnectableWhateverTheUmask(t *testing.T) {
	old := unix.Umask(0o077)
	defer unix.Umask(old)

	path := filepath.Join(t.TempDir(), "exec.sock")
	srv, err := Listen(path)
	if err != nil {
		t.Fatalf("Listen: %v", err)
	}
	defer func() { _ = srv.Close() }()

	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat socket: %v", err)
	}
	if got := info.Mode().Perm(); got != socketMode {
		t.Errorf("socket mode = %04o, want %04o — a umask-derived mode locks the uid-1000 client out "+
			"of the root-run isolated build tool's daemon", got, socketMode)
	}
}

// The socket path is the daemon's whole configuration, and it is required.
func TestRunDaemonRequiresExactlyOneSocketPath(t *testing.T) {
	for _, args := range [][]string{nil, {"/a", "/b"}} {
		if err := RunDaemon(args); err == nil {
			t.Errorf("RunDaemon(%v) = nil, want a usage error", args)
		}
	}
}

// The wait for the started reply is the QUEUE wait in front of a serialized daemon, so a caller must
// be able to give up on it. Expiry surfaces os.ErrDeadlineExceeded — distinguishable from a transport
// failure — and closes the connection, which is what the daemon reads as the client going away.
func TestStartDeadlineBoundsTheWaitForStarted(t *testing.T) {
	path := filepath.Join(t.TempDir(), "exec.sock")
	ln, err := net.Listen("unix", path)
	if err != nil {
		t.Fatalf("listen %s: %v", path, err)
	}
	// A listener that accepts and never replies is the daemon with a build already running.
	accepted := make(chan net.Conn, 1)
	go func() {
		c, err := ln.Accept()
		if err != nil {
			return
		}
		accepted <- c
	}()
	t.Cleanup(func() {
		_ = ln.Close()
		select {
		case c := <-accepted:
			_ = c.Close()
		default:
		}
	})

	stdio := devNull(t)
	_, err = Start(path, Command{
		Argv:          []string{"true"},
		Stdin:         stdio,
		Stdout:        stdio,
		Stderr:        stdio,
		StartDeadline: time.Now().Add(100 * time.Millisecond),
	})
	if !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("Start error = %v, want it to wrap os.ErrDeadlineExceeded", err)
	}

	// The other half of the guarantee: expiry CLOSES the connection, which is what the daemon reads
	// as the client having gone away — a caller that gave up on the queue must not leave a request
	// standing on the far side. The daemon side sees the request frame and then end-of-file.
	select {
	case c := <-accepted:
		defer func() { _ = c.Close() }()
		if err := c.SetReadDeadline(time.Now().Add(10 * time.Second)); err != nil {
			t.Fatalf("setting a read deadline on the daemon side: %v", err)
		}
		buf := make([]byte, 4096)
		for {
			if _, err := c.Read(buf); err != nil {
				if !errors.Is(err, io.EOF) {
					t.Errorf("the daemon side of the connection ended with %v, want io.EOF — expiry must close it", err)
				}
				return
			}
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the daemon side never saw the connection at all")
	}
}

// The deadline covers the queue wait and nothing else: once the command is running it is cleared, so
// a command that outlives it still reports its own status. There is deliberately no build timeout —
// the client's own lifetime is what bounds a build.
func TestStartDeadlineDoesNotBoundTheCommand(t *testing.T) {
	got := run(t, newDaemon(t), Command{
		Argv:          []string{"sh", "-c", "sleep 0.3; echo done"},
		StartDeadline: time.Now().Add(100 * time.Millisecond),
	}, "")
	if got.stdout != "done\n" {
		t.Errorf("stdout = %q, want the command to have run to completion", got.stdout)
	}
	if got.status != (Status{}) {
		t.Errorf("status = %+v, want a clean exit", got.status)
	}
}

// assertFailure asserts err is the daemon's typed failure with the expected reason.
func assertFailure(t *testing.T, err error, want FailReason) {
	t.Helper()
	var f *Failure
	if !errors.As(err, &f) {
		t.Fatalf("Start error = %v (%T), want a *Failure", err, err)
	}
	if f.Reason != want {
		t.Errorf("failure reason = %q, want %q (message %q)", f.Reason, want, f.Message)
	}
}

// dial opens a raw client connection for the tests that write requests onto the socket themselves.
func dial(t *testing.T, path string) *net.UnixConn {
	t.Helper()
	c, err := net.Dial("unix", path)
	if err != nil {
		t.Fatalf("dial %s: %v", path, err)
	}
	t.Cleanup(func() { _ = c.Close() })
	return c.(*net.UnixConn)
}

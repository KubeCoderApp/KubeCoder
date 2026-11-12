package cexec

import (
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// The interactive half of the production Exec seam runs for REAL below: attachTerminal drives a pty
// the TEST itself allocates, standing in for the operator's terminal, against the same in-process exec
// daemon the non-terminal tests use. Nothing here needs the harness to have a controlling terminal —
// go test's own stdio is a pipe on a CI agent — because the terminal under test is one the test made.
// The test process's own terminal state is never collateral either: raw mode, the resize and the copy
// pair all land on that private pty, and the process-wide SIGINT/SIGTERM/SIGHUP guard attachTerminal
// installs (which exits the process) is never fired.

// terminalBound bounds every wait in these tests — a line reaching the local terminal, and Run
// returning once the child ends. Both are immediate in practice; the bound exists so a copy path or a
// resize that stops working fails as an assertion here instead of hanging until go test reaps the
// binary.
const terminalBound = 30 * time.Second

// localTerminal is a pty pair the test owns: the SLAVE stands in for this process's terminal (it is
// what os.Stdin/Stdout/Stderr point at while the session runs) and the MASTER is the test's side of
// the glass — what it types on, what it reads back, and what it resizes.
type localTerminal struct {
	master *os.File
	slave  *os.File

	mu   sync.Mutex
	seen strings.Builder
	got  chan struct{}
}

// redirectTerminal points this process's stdio at a fresh pty the test owns and starts draining the
// master. Draining continuously matters: the child blocks once the pty it writes to fills, so a test
// that only read at its assertions could deadlock a session it meant to observe.
func redirectTerminal(t *testing.T) *localTerminal {
	t.Helper()
	master, slave := openLocalPTY(t)
	l := &localTerminal{master: master, slave: slave, got: make(chan struct{}, 1)}
	go func() {
		buf := make([]byte, 4096)
		for {
			n, err := master.Read(buf)
			if n > 0 {
				l.mu.Lock()
				l.seen.Write(buf[:n])
				l.mu.Unlock()
				select {
				case l.got <- struct{}{}:
				default:
				}
			}
			if err != nil {
				return
			}
		}
	}()
	swapStdio(t, slave, slave, slave)
	// Registered after the swap, so it runs BEFORE the globals are handed back: closing the terminal is
	// what releases the copy the session left blocked on a read of it, and that copy holds the very
	// stdin the restore below overwrites.
	t.Cleanup(func() {
		_ = slave.Close()
		_ = master.Close()
	})
	return l
}

// openLocalPTY allocates a pty pair the classic Linux way — the same recipe the exec daemon uses for
// the child's end. Both ends are opened O_NOCTTY: the test process must never acquire this terminal as
// its own controlling terminal.
func openLocalPTY(t *testing.T) (master, slave *os.File) {
	t.Helper()
	m, err := os.OpenFile("/dev/ptmx", os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		t.Fatalf("open /dev/ptmx: %v", err)
	}
	if err := unix.IoctlSetPointerInt(int(m.Fd()), unix.TIOCSPTLCK, 0); err != nil {
		_ = m.Close()
		t.Fatalf("unlock pty: %v", err)
	}
	n, err := unix.IoctlGetInt(int(m.Fd()), unix.TIOCGPTN)
	if err != nil {
		_ = m.Close()
		t.Fatalf("read pty number: %v", err)
	}
	name := "/dev/pts/" + strconv.Itoa(n)
	s, err := os.OpenFile(name, os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		_ = m.Close()
		t.Fatalf("open %s: %v", name, err)
	}
	return m, s
}

// waitFor blocks until want has arrived on the local terminal and returns everything seen so far. It
// matches inside a line rather than on a whole one: how many carriage returns the local terminal's
// output processing puts before a newline is not what any of these tests are about.
func (l *localTerminal) waitFor(t *testing.T, want string) string {
	t.Helper()
	deadline := time.After(terminalBound)
	for {
		if s := l.text(); strings.Contains(s, want) {
			return s
		}
		select {
		case <-l.got:
		case <-deadline:
			t.Fatalf("%q never reached the local terminal within %s; it carried %q", want, terminalBound, l.text())
		}
	}
}

func (l *localTerminal) text() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.seen.String()
}

// typed writes on the master, which is what the child reads once the copy pair carries it across.
func (l *localTerminal) typed(t *testing.T, s string) {
	t.Helper()
	if _, err := l.master.WriteString(s); err != nil {
		t.Fatalf("typing %q on the local terminal: %v", s, err)
	}
}

// resize changes the local terminal's size. It does NOT deliver the SIGWINCH that a real terminal
// emulator's resize would: this pty has no session attached, so no foreground process group exists for
// the kernel to signal, and the test raises it explicitly instead.
func (l *localTerminal) resize(t *testing.T, rows, cols uint16) {
	t.Helper()
	if err := unix.IoctlSetWinsize(int(l.master.Fd()), unix.TIOCSWINSZ, &unix.Winsize{Row: rows, Col: cols}); err != nil {
		t.Fatalf("resizing the local terminal to %dx%d: %v", rows, cols, err)
	}
}

// termios reads the local terminal's line-discipline settings — the state term.MakeRaw rewrites and
// term.Restore must put back.
func (l *localTerminal) termios(t *testing.T) unix.Termios {
	t.Helper()
	st, err := unix.IoctlGetTermios(int(l.slave.Fd()), unix.TCGETS)
	if err != nil {
		t.Fatalf("reading the local terminal's termios: %v", err)
	}
	return *st
}

// terminalRun is one interactive session under test: Run on its own goroutine, since attachTerminal
// blocks until the child ends.
type terminalRun struct {
	code chan int
	over bool
}

// announce is the preamble every interactive body under test carries. `ready` says the child has its
// terminal set up: nothing may be typed at it before that arrives, or the reply would be echoed back
// or read by the wrong command.
const announce = `stty -echo; echo ready; `

// runOnTerminal drives Run through the PRODUCTION seams — the real terminal detection, the real Exec
// seam and, since both of this process's redirected streams are now a tty, the PTY decision that puts
// attachTerminal in the path — with body as the interactive command, and returns once the child has
// announced itself.
func runOnTerminal(t *testing.T, local *localTerminal, d Deps, body string) *terminalRun {
	t.Helper()
	r := &terminalRun{code: make(chan int, 1)}
	// Registered before the session exists, because a test that fails BEFORE the child announces itself
	// needs this too: the daemon fixture's shutdown waits for every in-flight command, so a survivor
	// would park it and turn an assertion failure into a go-test binary timeout.
	t.Cleanup(func() {
		if r.over {
			return
		}
		reapOwnChildren(t)
		select {
		case <-r.code:
		case <-time.After(terminalBound):
			t.Errorf("Run did not return within %s of its child being reaped", terminalBound)
		}
	})
	go func() { r.code <- Run(d, []string{"tool", "sh", "-c", announce + body}) }()
	local.waitFor(t, "ready")
	return r
}

// wait returns the exit code Run mapped, once the child has ended.
func (r *terminalRun) wait(t *testing.T) int {
	t.Helper()
	select {
	case code := <-r.code:
		r.over = true
		return code
	case <-time.After(terminalBound):
		t.Fatalf("Run did not return within %s — the session never ended", terminalBound)
		return 0
	}
}

// reapOwnChildren kills the process group of every process still parented to this test binary. The
// exec daemon runs in-process, so the commands it starts are this binary's own children and nothing
// else is: killing by group takes their descendants (a wedged `sleep`) with them. It runs from a
// cleanup, so it reports rather than aborts — a Fatal here would skip the cleanups behind it,
// including the daemon fixture's own shutdown.
func reapOwnChildren(t *testing.T) {
	t.Helper()
	entries, err := os.ReadDir("/proc")
	if err != nil {
		t.Errorf("reading /proc to reap the session's child: %v", err)
		return
	}
	self := strconv.Itoa(os.Getpid())
	// A child sampled between fork and its own setpgid still reads as this binary's group; killing that
	// group takes go test with it, so the sweep skips it and lets t.Cleanup's own timeout report instead.
	own := unix.Getpgrp()
	for _, e := range entries {
		pid, err := strconv.Atoi(e.Name())
		if err != nil {
			continue
		}
		status, err := os.ReadFile("/proc/" + e.Name() + "/status")
		if err != nil {
			continue
		}
		for _, line := range strings.Split(string(status), "\n") {
			ppid, ok := strings.CutPrefix(line, "PPid:")
			if !ok {
				continue
			}
			if strings.TrimSpace(ppid) == self {
				if pgid, err := unix.Getpgid(pid); err == nil && pgid != own {
					_ = unix.Kill(-pgid, unix.SIGKILL)
				}
			}
			break
		}
	}
}

// terminalDeps wires Run onto a real daemon with the PRODUCTION terminal seams: detectTerm really
// stats the redirected stdio (a pty, so it reports a terminal and the PTY decision holds) and
// attachExec really takes the interactive branch.
func terminalDeps(t *testing.T) (Deps, *strings.Builder) {
	t.Helper()
	d, errb := realDeps(t, daemonOn(t), attachExec)
	d.Term = detectTerm
	return d, errb
}

// Slice 253 R1 on the terminal transport: the daemon killed under a running interactive command is
// the same connection lost, read off the same socket. 125, the lost line, and the local terminal
// handed back as it was found.
func TestAttachTerminalDaemonKilledUnderARunningCommandIsAConnectionLost(t *testing.T) {
	local := redirectTerminal(t)
	before := local.termios(t)
	socket, killDaemon := daemonProcess(t)
	d, errb := realDeps(t, socket, attachExec)
	d.Term = detectTerm
	pidFile := filepath.Join(t.TempDir(), "command.pid")

	run := runOnTerminal(t, local, d, "echo $$ > "+pidFile+"; exec sleep 300")
	killCommand := runningCommandGroup(t, pidFile)

	killDaemon()
	killCommand()

	if code := run.wait(t); code != exitTransport {
		t.Fatalf("Run = %d, want %d (stderr %q)", code, exitTransport, errb.String())
	}
	assertConnectionLostLine(t, errb.String())
	if after := local.termios(t); after != before {
		t.Errorf("the local terminal was left as %+v, want it restored to %+v", after, before)
	}
}

// The other side of that split on the terminal transport: a socket nothing ever serves is a tool never
// reached, not a connection lost. 125, the never-reached line carrying the dial's own error, and none
// of the lost line's words.
func TestAttachTerminalUnservedSocketIsATransportFailure(t *testing.T) {
	shrinkDialRetry(t, 200*time.Millisecond)
	redirectTerminal(t)
	d, errb := realDeps(t, filepath.Join(t.TempDir(), "nobody-home.sock"), attachExec)
	d.Term = detectTerm

	if code := Run(d, []string{"tool", "true"}); code != exitTransport {
		t.Fatalf("Run = %d, want %d (stderr %q)", code, exitTransport, errb.String())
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

// The interactive command's own dial rides out the wait too: a sidecar that binds only once the
// probe's window is spent still gets the session, after the probe's warning.
func TestAttachTerminalRidesOutASidecarThePreflightGaveUpOn(t *testing.T) {
	const window = time.Second
	shrinkDialRetry(t, window)
	local := redirectTerminal(t)
	path := filepath.Join(t.TempDir(), "exec.sock")
	daemonAfter(t, path, window+window/2)
	d, errb := realDeps(t, path, attachExec)
	d.Term = detectTerm

	run := runOnTerminal(t, local, d, `echo served`)
	if code := run.wait(t); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	local.waitFor(t, "served")
	if !strings.Contains(errb.String(), "preflight probe could not run") {
		t.Errorf("stderr = %q, want the probe's warning — the socket bound after the probe's window", errb.String())
	}
}

// The copy pair, for real and in both directions: what the operator types crosses the local terminal
// into the remote pty and the child reads it, and what the child writes comes back out on the local
// terminal — the WHOLE stream, kilobytes of it over many read/write cycles, down to the line the child
// wrote as it exited.
func TestAttachTerminalCopiesBetweenTheLocalTerminalAndTheChild(t *testing.T) {
	local := redirectTerminal(t)
	d, errb := terminalDeps(t)

	run := runOnTerminal(t, local, d, `read line; echo "child read: $line"; i=0; while [ $i -lt 500 ]; do echo "bulk $i"; i=$((i+1)); done; echo end-of-stream`)
	local.typed(t, "ping\n")

	if code := run.wait(t); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	// Run returning means the session drained into the local terminal; the transcript is filled by the
	// drain goroutine reading it back out, which is a separate consumer and needs waiting on.
	out := local.waitFor(t, "end-of-stream")
	if !strings.Contains(out, "child read: ping") {
		t.Errorf("the local terminal carried %q, want the typed line back through the child", out)
	}
}

// V15 on the real thing: the interactive path puts the caller's own terminal into raw mode for the
// duration and hands it back exactly as it found it.
func TestAttachTerminalInstallsRawModeAndRestoresIt(t *testing.T) {
	local := redirectTerminal(t)
	d, errb := terminalDeps(t)

	before := local.termios(t)
	if before.Lflag&unix.ECHO == 0 || before.Lflag&unix.ICANON == 0 {
		t.Fatalf("a fresh pty came up without ECHO/ICANON (lflag %#x), so the raw-mode assertion below would be vacuous", before.Lflag)
	}

	run := runOnTerminal(t, local, d, `read line`)
	during := local.termios(t)
	if during.Lflag&unix.ECHO != 0 || during.Lflag&unix.ICANON != 0 {
		t.Errorf("the caller's terminal ran with lflag %#x, want ECHO and ICANON cleared — the session owns the terminal raw", during.Lflag)
	}

	local.typed(t, "done\n")
	if code := run.wait(t); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	if after := local.termios(t); after != before {
		t.Errorf("the caller's terminal was left as %+v, want the state it had before the session (%+v)", after, before)
	}
}

// The window size, both at the start and on every later change: the size the local terminal has when
// the command starts is the size the child's terminal comes up with, and a SIGWINCH is carried across
// as a local ioctl on the pty master, so the child's OWN terminal really resizes. The child observes
// it the way any interactive program does — the kernel signals the pty's foreground process group when
// its size changes — which is also what makes this deterministic without polling.
func TestAttachTerminalResizeReachesTheChildsTerminal(t *testing.T) {
	local := redirectTerminal(t)
	local.resize(t, 24, 80)
	d, errb := terminalDeps(t)

	// `armed` follows the trap, so a SIGWINCH raised after it cannot land on the default disposition
	// (ignore) and be lost. The background sleep is what the shell waits ON — POSIX has `wait` return
	// as soon as a trapped signal has run its handler, so the child reports its new size the moment the
	// resize reaches it, with nothing polling and nothing sleeping on the test's side. It is kept off
	// the terminal and reaped by pid, because it outlives the command that parked on it whenever the
	// hangup that would otherwise reap it is ignored: a background process still holding the pty is the
	// subject of its own test below, and no business of this one.
	// The pid lands before `armed` does, because `armed` is what releases the test to raise the signal
	// the trap exits on: a capture after it races that exit and loses the sleep.
	parked := filepath.Join(t.TempDir(), "parked.pid")
	run := runOnTerminal(t, local, d, `stty size; trap 'stty size; exit 0' WINCH; sleep 300 </dev/null >/dev/null 2>&1 & echo $! >`+parked+`; echo armed; wait`)
	t.Cleanup(func() { killSurvivor(t, parked) })
	seen := local.waitFor(t, "armed")
	if !strings.Contains(seen, "24 80") {
		t.Fatalf("the child's terminal came up carrying %q, want the local terminal's own 24x80 — the initial size travels with the request", seen)
	}

	local.resize(t, 40, 100)
	if err := unix.Kill(os.Getpid(), unix.SIGWINCH); err != nil {
		t.Fatalf("raising SIGWINCH: %v", err)
	}
	local.waitFor(t, "40 100")

	if code := run.wait(t); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
}

// The session ends with the COMMAND, not with the last process holding its terminal. A descendant the
// command backgrounded keeps a copy of the pty, and nothing is guaranteed to take it away: the hangup
// the kernel sends when the session leader exits is ignorable — `nohup` and every daemon that reloads
// on SIGHUP ignore it, and a cexec running under a parent that ignored SIGHUP passes that disposition
// down its whole process tree. So the survivor below really does outlive the command with the terminal
// still open, and Run must return anyway.
func TestAttachTerminalReturnsWhileADescendantStillHoldsTheTerminal(t *testing.T) {
	local := redirectTerminal(t)
	d, errb := terminalDeps(t)

	dir := t.TempDir()
	pidFile, armed := filepath.Join(dir, "survivor.pid"), filepath.Join(dir, "armed")
	if err := unix.Mkfifo(armed, 0o600); err != nil {
		t.Fatalf("mkfifo %s: %v", armed, err)
	}

	// The command does not exit until the survivor has announced itself through the fifo, so the
	// terminal is genuinely held by a SIGHUP-proof process by the time the session ends — no ordering
	// is left to chance and nothing sleeps.
	run := runOnTerminal(t, local, d, `sh -c 'trap "" HUP; echo $$ >`+pidFile+`; echo up >`+armed+`; exec sleep 300' & read up <`+armed+`; echo handed-over`)
	// Registered after the run, so it runs BEFORE the cleanup that waits for Run: releasing the pty is
	// what lets a Run this test failed on finish at all.
	t.Cleanup(func() { killSurvivor(t, pidFile) })
	local.waitFor(t, "handed-over")

	if code := run.wait(t); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}

	pid := survivorPID(t, pidFile)
	if err := unix.Kill(pid, 0); err != nil {
		t.Fatalf("the survivor (pid %d) was already gone when Run returned (%v), so nothing held the terminal and this test proves nothing", pid, err)
	}
	if link, err := os.Readlink("/proc/" + strconv.Itoa(pid) + "/fd/1"); err != nil || !strings.HasPrefix(link, "/dev/pts/") {
		t.Fatalf("the survivor's stdout is %q (%v), want the command's own pty — holding it is what keeps the master from ever reaching end-of-file", link, err)
	}
}

// The other side of the same bound, and the direction it exists to serve: output not yet on the local
// terminal when the command exits is WAITED for rather than truncated. Returning early is what loses
// it — Run returning is cexec's own last act, and a process that has exited copies nothing more — so
// what this pins is an ORDERING: the line is on the terminal BEFORE Run returns, not merely at some
// point afterwards. The `after-run` sentinel is what makes that ordering observable rather than a
// race against the transcript reader: written on the local terminal's own slave, the file os.Stdout
// was during the session, it travels the identical path, so anything the drain delivered is ahead of
// it in the terminal's buffer and anything it truncated can only land behind.
//
// The tail is a descendant's, because a tail the command wrote itself is normally already copied by
// the time its exit status crosses the socket — which is exactly how a bound of 1ns survived the rest
// of this file. The fifo puts the descendant at its wait BEFORE the command exits, so the line lands
// while attachTerminal is draining and cannot pass by having been copied before the session ended.
func TestAttachTerminalDrainsOutputArrivingAfterTheCommandExits(t *testing.T) {
	local := redirectTerminal(t)
	d, errb := terminalDeps(t)

	dir := t.TempDir()
	pidFile, armed := filepath.Join(dir, "late.pid"), filepath.Join(dir, "armed")
	if err := unix.Mkfifo(armed, 0o600); err != nil {
		t.Fatalf("mkfifo %s: %v", armed, err)
	}

	// `trap "" HUP` precedes the wait so the ignored disposition is inherited by it: the hangup the
	// kernel sends the foreground group when the session leader exits must not cut the wait short. The
	// delay is what both directions turn on — long enough to outlast the socket round trip that carries
	// the exit status back, a small fraction of the drain bound it must fit inside.
	run := runOnTerminal(t, local, d, `sh -c 'trap "" HUP; echo $$ >`+pidFile+`; echo up >`+armed+`; sleep 0.25; echo tail-after-the-command' & read up <`+armed+`; echo command-done`)
	// Registered after the run, so it runs BEFORE the cleanup that waits for Run.
	t.Cleanup(func() { killSurvivor(t, pidFile) })

	if code := run.wait(t); code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}
	if _, err := local.slave.WriteString("after-run\n"); err != nil {
		t.Fatalf("marking the local terminal after Run returned: %v", err)
	}

	out := local.waitFor(t, "after-run")
	tail := strings.Index(out, "tail-after-the-command")
	if tail < 0 || tail > strings.Index(out, "after-run") {
		t.Errorf("the local terminal carried %q, want the command's last line drained onto it BEFORE Run returned", out)
	}
}

// -T at a terminal, the case a byte-exact pipe through cexec turns on: stdin piped, stdout the
// operator's terminal. No PTY is allocated, so the child gets the caller's OWN streams: its stdin is
// the pipe with every byte unchanged, a carriage return included, and its stdout is the very terminal
// the test opened — not one the daemon made — so it is still a tty to the command.
func TestForcedOffAtATerminalHandsTheChildTheCallersOwnStreams(t *testing.T) {
	local := redirectTerminal(t)
	inR, inW, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}
	t.Cleanup(func() { _ = inR.Close() })
	go func() {
		_, _ = inW.WriteString("one\r\ntwo\n")
		_ = inW.Close()
	}()
	swapStdio(t, inR, local.slave, local.slave)
	d, errb := terminalDeps(t)

	code := Run(d, []string{"-T", "tool", "sh", "-c", `printf 'stdin='; readlink /proc/self/fd/0; ` +
		`printf 'stdout='; readlink /proc/self/fd/1; [ -t 1 ] && echo stdout-is-a-tty; ` +
		`echo "bytes=$(od -An -tx1 | tr -d ' \n')"; echo end-of-report`})
	if code != 0 {
		t.Fatalf("Run = %d, want 0 (stderr %q)", code, errb.String())
	}

	out := strings.ReplaceAll(local.waitFor(t, "end-of-report"), "\r", "")
	for _, want := range []string{
		"stdin=pipe:",
		"stdout=" + local.slave.Name() + "\n",
		"stdout-is-a-tty\n",
		"bytes=6f6e650d0a74776f0a\n",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("the local terminal carried %q, want %q in it", out, want)
		}
	}
}

// survivorPID reads the pid the deliberately-surviving descendant wrote before it took over the
// terminal.
func survivorPID(t *testing.T, pidFile string) int {
	t.Helper()
	raw, err := os.ReadFile(pidFile)
	if err != nil {
		t.Fatalf("reading the survivor's pid: %v", err)
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(raw)))
	if err != nil {
		t.Fatalf("the survivor's pid file held %q: %v", raw, err)
	}
	return pid
}

// killSurvivor reaps a background process the command left behind. It is orphaned by then — the
// command that started it is gone — so reapOwnChildren cannot see it, and the hangup that would
// otherwise reap it is ignored: deliberately by the descendant the drain test arms, ambiently under a
// nohup'd parent by the sleep the resize test parks on. Either way a test leaves no process behind.
func killSurvivor(t *testing.T, pidFile string) {
	t.Helper()
	raw, err := os.ReadFile(pidFile)
	if err != nil {
		// The command never got as far as arming one; reapOwnChildren covers whatever it did leave.
		return
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(raw)))
	if err != nil {
		t.Errorf("the survivor's pid file held %q: %v", raw, err)
		return
	}
	_ = unix.Kill(pid, unix.SIGKILL)
}

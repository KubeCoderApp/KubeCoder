package execsock

import (
	"bufio"
	"bytes"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// What a build leaves running is ended by a daemon that is a PROCESS of its own here, this test binary
// under the daemon's invocation name: being a child subreaper is a property of the whole process, and a
// process that is not below the daemon can only be told from one that is when the test is not itself
// the daemon.

const (
	// buildDaemonArgv0 is the invocation name TestMain serves the build daemon under, over the root
	// kanikoRootVar names.
	buildDaemonArgv0 = "kanikod"
	kanikoRootVar    = "TEST_KANIKO_ROOT"
	// leftoversBound is how long a test waits on a daemon that answers at once when all is well.
	leftoversBound = 20 * time.Second
)

// service stands in for a server that detaches, nginx say: `service <dir> <below>` starts <below> more
// of itself under it, each in a session of its own, reports its pid on <dir>/up and then blocks for
// good. Nothing it holds open is the build's.
const service = `#!/bin/sh
if [ "$2" -gt 0 ]; then
	setsid "$0" "$1" $(($2 - 1)) &
fi
echo $$ > "$1/up"
read -r _ < "$1/never"
`

// newServiceDir holds the service and the two fifos it uses. It is not under the kaniko root, so no
// sweep takes it.
func newServiceDir(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "service"), []byte(service), 0o755); err != nil {
		t.Fatalf("write the service: %v", err)
	}
	for _, name := range []string{"up", "never"} {
		if err := unix.Mkfifo(filepath.Join(dir, name), 0o600); err != nil {
			t.Fatalf("mkfifo %s: %v", name, err)
		}
	}
	return dir
}

// detach is the shell that starts a service with one process below it, both orphaned at once, and
// prints `pids <pid> <pid>` when both are up.
func detach(dir string) string {
	return fmt.Sprintf(`
		exec 3<>%[1]s/up
		(setsid %[1]s/service %[1]s 1 </dev/null >/dev/null 2>&1 3>&- &)
		read -r first <&3
		read -r second <&3
		echo "pids $first $second"
	`, dir)
}

// pids reads the two processes a detach reported.
func pids(t *testing.T, out string) []int {
	t.Helper()
	got := reportedPids(t, out, "pids")
	if len(got) != 2 {
		t.Fatalf("the service reported %d processes, want 2: %q", len(got), out)
	}
	return got
}

// reportedPids reads the pids on the `<key> …` report line, and kills those processes at the test's
// end if they are still there, so a test that fails leaves nothing behind.
func reportedPids(t *testing.T, out, key string) []int {
	t.Helper()
	var got []int
	for _, field := range strings.Fields(reported(t, out, key)) {
		pid, err := strconv.Atoi(field)
		if err != nil {
			t.Fatalf("a service reported pid %q", field)
		}
		got = append(got, pid)
		t.Cleanup(func() {
			if running(pid) {
				_ = unix.Kill(pid, unix.SIGKILL)
			}
		})
	}
	return got
}

// running reports whether pid is a process that has not exited; a zombie has.
func running(pid int) bool {
	stat, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid))
	return err == nil && !bytes.Contains(stat, []byte(") Z "))
}

// newBuildDaemonProcess starts the production build daemon over root as a process of its own and
// returns its socket.
func newBuildDaemonProcess(t *testing.T, root string) string {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("Executable: %v", err)
	}
	sock := filepath.Join(t.TempDir(), "exec.sock")
	cmd := &exec.Cmd{
		Path: exe,
		Args: []string{buildDaemonArgv0, sock},
		Env:  append(os.Environ(), kanikoRootVar+"="+root),
	}
	if err := cmd.Start(); err != nil {
		t.Fatalf("starting the build daemon process: %v", err)
	}
	t.Cleanup(func() {
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
	})
	deadline := time.Now().Add(leftoversBound)
	for {
		c, err := net.Dial("unix", sock)
		if err == nil {
			_ = c.Close()
			return sock
		}
		if time.Now().After(deadline) {
			t.Fatalf("the build daemon process did not serve %s within %s: %v", sock, leftoversBound, err)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// bystander starts a service that no build started and returns its processes. Detached and orphaned
// like the one a build leaves, same user, same PID namespace, it differs from that one only in not
// being below the daemon, which is how every other container's processes differ from a build's.
func bystander(t *testing.T) []int {
	t.Helper()
	out, err := exec.Command("sh", "-c", detach(newServiceDir(t))).Output()
	if err != nil {
		t.Fatalf("starting the bystander: %v", err)
	}
	return pids(t, string(out))
}

// assertEnded asserts that every process the build left is gone and that the bystander still runs.
func assertEnded(t *testing.T, left, others []int) {
	t.Helper()
	for _, pid := range left {
		if running(pid) {
			t.Errorf("process %d, which the build left running, still runs", pid)
		}
	}
	for _, pid := range others {
		if !running(pid) {
			t.Errorf("process %d, which no build started, was ended", pid)
		}
	}
}

// A process that made itself a daemon left the build's process group, so nothing that ends the build
// reaches it: it would run on as root, holding its port in the whole pod. It is gone by the time the
// client has the build's status, which is before the next build can start, and the build says so on its
// own stderr. Whether the build succeeded changes nothing, its status included.
func TestBuildEndsTheDaemonItLeftRunning(t *testing.T) {
	for name, exit := range map[string]int{"a build that succeeded": 0, "a build that failed": 9} {
		t.Run(name, func(t *testing.T) {
			others := bystander(t)
			sock := newBuildDaemonProcess(t, newFakeKaniko(t))

			got := run(t, sock, Command{
				Argv: []string{"--no-push"},
				Env:  []string{"BUILD_STEP=" + detach(newServiceDir(t)), fmt.Sprintf("EXECUTOR_EXIT=%d", exit)},
			}, "")

			assertEnded(t, pids(t, got.stdout), others)
			if want := "kanikod: ended 2 processes this build left running: service\n"; got.stderr != want {
				t.Errorf("the build's stderr = %q, want %q", got.stderr, want)
			}
			if got.status != (Status{Code: exit}) {
				t.Errorf("the build reported %+v, want exit %d", got.status, exit)
			}
		})
	}
}

// A client that goes away takes its build's process group with it, which reaches neither a daemon nor
// the step that is running: kaniko gives each step a group of its own. Both are gone before the next
// build runs, and the line still goes out, since the stderr of a client that left can have a reader.
func TestBuildWhoseClientLeftEndsWhatItLeftRunning(t *testing.T) {
	others := bystander(t)
	sock := newBuildDaemonProcess(t, newFakeKaniko(t))
	dir := newServiceDir(t)
	step := detach(dir) + fmt.Sprintf(`
		setsid %[1]s/service %[1]s 0 </dev/null >/dev/null 2>&1 3>&- &
		read -r step <&3
		echo "step $step"
		read -r _ < %[1]s/never
	`, dir)

	outR, outW := pipe(t)
	errR, errW := pipe(t)
	sess, err := Start(sock, Command{
		Argv: []string{"--no-push"}, Env: []string{"BUILD_STEP=" + step},
		Stdin: devNull(t), Stdout: outW, Stderr: errW,
	})
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	_ = outW.Close()
	_ = errW.Close()
	var out strings.Builder
	lines := bufio.NewScanner(outR)
	for lines.Scan() {
		out.WriteString(lines.Text() + "\n")
		if strings.HasPrefix(lines.Text(), "step ") {
			break
		}
	}
	left := append(pids(t, out.String()), reportedPids(t, out.String(), "step")...)
	if err := sess.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}

	if got := runBuild(t, sock, "--no-push"); got.status != (Status{}) || got.stderr != "" {
		t.Errorf("the next build reported %+v and stderr %q, want a clean, silent exit", got.status, got.stderr)
	}

	assertEnded(t, left, others)
	said, err := io.ReadAll(errR)
	if err != nil {
		t.Fatalf("read the abandoned build's stderr: %v", err)
	}
	if want := "kanikod: ended 3 processes this build left running: service\n"; string(said) != want {
		t.Errorf("the abandoned build's stderr = %q, want %q", said, want)
	}
}

// A step that stops the service it started and waits for the pid to disappear is an ordinary step, and
// it must not wait on a zombie: the daemon adopted the service, so the daemon reaps it while the build
// runs. That build left nothing, so it says nothing.
func TestBuildReapsAServiceItsOwnStepStopped(t *testing.T) {
	sock := newBuildDaemonProcess(t, newFakeKaniko(t))
	step := detach(newServiceDir(t)) + `
		kill -9 "$first" "$second"
		tries=0
		while kill -0 "$first" 2>/dev/null || kill -0 "$second" 2>/dev/null; do
			tries=$((tries + 1))
			if [ "$tries" -gt 500 ]; then echo "zombies yes"; exit 7; fi
			sleep 0.01
		done
		echo "zombies no"
	`

	got := run(t, sock, Command{Argv: []string{"--no-push"}, Env: []string{"BUILD_STEP=" + step}}, "")

	if zombies := reported(t, got.stdout, "zombies"); zombies != "no" {
		t.Error("the step's own service stayed a zombie after the step killed it")
	}
	if got.status != (Status{}) || got.stderr != "" {
		t.Errorf("the build reported %+v and stderr %q, want a clean, silent exit", got.status, got.stderr)
	}
}

// The line is written straight to whatever the client's stderr is, so a full pipe nobody reads blocks
// it. That holds the build slot only as long as the client is there: once it has gone, the next build
// gets its turn.
func TestUnreadStderrDoesNotHoldTheSlot(t *testing.T) {
	sock := newBuildDaemonProcess(t, newFakeKaniko(t))
	outR, outW := pipe(t)
	_, errW := pipe(t)
	size, err := unix.FcntlInt(errW.Fd(), unix.F_SETPIPE_SZ, os.Getpagesize())
	if err != nil {
		t.Fatalf("shrink the stderr pipe: %v", err)
	}
	if _, err := errW.Write(make([]byte, size)); err != nil {
		t.Fatalf("fill the stderr pipe: %v", err)
	}
	sess, err := Start(sock, Command{
		Argv: []string{"--no-push"}, Env: []string{"BUILD_STEP=" + detach(newServiceDir(t))},
		Stdin: devNull(t), Stdout: outW, Stderr: errW,
	})
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	_ = outW.Close()
	out, err := io.ReadAll(outR) // ends with the executor, so what is left of the build is the line
	if err != nil {
		t.Fatalf("read the build's stdout: %v", err)
	}
	pids(t, string(out))
	if err := sess.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}

	got := run(t, sock, Command{Argv: []string{"--no-push"}, StartDeadline: time.Now().Add(leftoversBound)}, "")

	if got.status != (Status{}) {
		t.Errorf("the next build reported %+v, want a clean exit", got.status)
	}
}

// pipe is an os.Pipe closed at the test's end.
func pipe(t *testing.T) (r, w *os.File) {
	t.Helper()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}
	t.Cleanup(func() { _ = r.Close(); _ = w.Close() })
	return r, w
}

// A process picks its own name, so the name can hold what delimits it.
func TestParseStat(t *testing.T) {
	cases := []struct {
		stat   string
		name   string
		parent int
	}{
		{"42 (nginx) S 7 42 42 0 -1", "nginx", 7},
		{"42 (a) S 1 (b) Z 7 42 42 0 -1", "a) S 1 (b", 7},
	}
	for _, c := range cases {
		if name, parent, err := parseStat([]byte(c.stat)); err != nil || name != c.name || parent != c.parent {
			t.Errorf("parseStat(%q) = %q, %d, %v; want %q, %d", c.stat, name, parent, err, c.name, c.parent)
		}
	}
	for _, stat := range []string{"", "42 nginx S 7", "42 (nginx)", "42 (nginx) S seven"} {
		if _, _, err := parseStat([]byte(stat)); err == nil {
			t.Errorf("parseStat(%q) gave no error", stat)
		}
	}
}

// The line names each program once, however many processes ran it.
func TestNamesAreDistinct(t *testing.T) {
	got := names([]child{{1, "nginx"}, {2, "sh"}, {3, "nginx"}})
	if !slices.Equal(strings.Split(got, ", "), []string{"nginx", "sh"}) {
		t.Errorf("names = %q, want nginx, sh", got)
	}
}

package sandbox

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"

	"golang.org/x/sys/unix"
)

// probeName is the argv[0] under which this test binary is the command Start boxes: it reports who
// it runs as and what it can write.
const probeName = "sandboxprobe"

// TestMain lets this test binary stand in for the worker binary on both sides of the box: os.Executable
// is what Start re-execs as the init, and the probe is the command the init execs.
func TestMain(m *testing.M) {
	switch filepath.Base(os.Args[0]) {
	case InitName:
		os.Exit(RunInit(os.Args[1:], os.Stderr))
	case probeName:
		os.Exit(probe(os.Args[1]))
	}
	os.Exit(m.Run())
}

// probeReport is what the probe saw from inside the box.
type probeReport struct {
	Status     map[string]string `json:"status"`
	NS         map[string]string `json:"ns"`
	CwdWrite   string            `json:"cwdWrite"`
	OutsideErr string            `json:"outsideErr"`
}

// probe writes a file relative to its working directory and one under outside, and reports the
// results with its /proc/self/status capability and identity lines and its namespaces.
func probe(outside string) int {
	r := probeReport{Status: map[string]string{}, NS: map[string]string{}}
	if err := os.WriteFile("written-from-cwd", []byte("x"), 0o644); err != nil {
		r.CwdWrite = err.Error()
	}
	if err := os.WriteFile(filepath.Join(outside, "written-outside"), []byte("x"), 0o644); err != nil {
		r.OutsideErr = errors.Unwrap(err).Error()
	}
	status, _ := os.ReadFile("/proc/self/status")
	for _, line := range strings.Split(string(status), "\n") {
		if k, v, ok := strings.Cut(line, ":"); ok {
			r.Status[k] = strings.TrimSpace(v)
		}
	}
	for _, ns := range []string{"user", "mnt", "net", "pid"} {
		r.NS[ns], _ = os.Readlink("/proc/self/ns/" + ns)
	}
	_ = json.NewEncoder(os.Stdout).Encode(r)
	return 0
}

// The box runs the command boxed or not at all. Where it can be built (an env pod under the
// kubecoder-sandbox profile) the probe runs as the caller's uid with no capabilities, in a user and
// mount namespace of its own and the caller's network and PID namespaces, writes its working
// directory — entered after the mounts — and is refused outside the scope. Where it cannot (the
// containerd default profile denies the mounts; a root caller is refused) Start fails with a
// *BoxError and nothing was written: never a fall-through to running the command unboxed.
func TestStartRunsTheCommandBoxedOrNotAtAll(t *testing.T) {
	in, out := realTempDir(t), realTempDir(t)
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	var stdout bytes.Buffer
	cmd := &exec.Cmd{Path: self, Args: []string{probeName, out}, Dir: in, Stdout: &stdout, Stderr: os.Stderr}

	err = Start(cmd, Scope{Writable: []string{in}})
	if err != nil {
		var box *BoxError
		if !errors.As(err, &box) {
			t.Fatalf("Start = %v (%T), want a *BoxError", err, err)
		}
		for _, f := range []string{filepath.Join(in, "written-from-cwd"), filepath.Join(out, "written-outside")} {
			if _, statErr := os.Stat(f); !errors.Is(statErr, os.ErrNotExist) {
				t.Errorf("the box failed (%v) yet %s exists: the command ran", err, f)
			}
		}
		t.Logf("the box cannot be built here, and refused: %v", err)
		return
	}
	if err := cmd.Wait(); err != nil {
		t.Fatalf("the boxed probe failed: %v", err)
	}
	var r probeReport
	if err := json.Unmarshal(stdout.Bytes(), &r); err != nil {
		t.Fatalf("probe report %q: %v", stdout.String(), err)
	}
	if r.CwdWrite != "" {
		t.Errorf("the write into the working directory, a writable root, failed: %s", r.CwdWrite)
	}
	if r.OutsideErr != unix.EROFS.Error() {
		t.Errorf("the write outside the scope gave %q, want %q", r.OutsideErr, unix.EROFS.Error())
	}
	uid := os.Getuid()
	if got := strings.Fields(r.Status["Uid"]); len(got) == 0 || got[0] != strconv.Itoa(uid) {
		t.Errorf("the probe ran as Uid %q, want %d", r.Status["Uid"], uid)
	}
	for _, set := range []string{"CapInh", "CapPrm", "CapEff", "CapAmb"} {
		if r.Status[set] != "0000000000000000" {
			t.Errorf("the probe's %s = %s, want none", set, r.Status[set])
		}
	}
	if r.Status["NoNewPrivs"] != "1" {
		t.Errorf("the probe's NoNewPrivs = %s, want 1", r.Status["NoNewPrivs"])
	}
	for ns, wantSame := range map[string]bool{"user": false, "mnt": false, "net": true, "pid": true} {
		mine, _ := os.Readlink("/proc/self/ns/" + ns)
		if (r.NS[ns] == mine) != wantSame {
			t.Errorf("the probe's %s namespace %s against the caller's %s: want same=%v", ns, r.NS[ns], mine, wantSame)
		}
	}
}

func realTempDir(t *testing.T) string {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return dir
}

// A root that resolves elsewhere since it was resolved fails the start with a *BoxError naming it,
// the init's first step, and the command never runs. A root caller is refused, and a host denying
// user namespaces fails the clone, before the init runs.
func TestStartRefusesARootThatResolvesElsewhere(t *testing.T) {
	if os.Getuid() == 0 {
		t.Skip("the box refuses a root caller before its init runs")
	}
	in, out := realTempDir(t), realTempDir(t)
	link := filepath.Join(out, "link")
	if err := os.Symlink(in, link); err != nil {
		t.Fatal(err)
	}
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := &exec.Cmd{Path: self, Args: []string{probeName, out}, Dir: in, Stderr: os.Stderr}

	err = Start(cmd, Scope{Writable: []string{in, link}})
	var box *BoxError
	if !errors.As(err, &box) {
		t.Fatalf("Start = %v (%T), want a *BoxError", err, err)
	}
	if strings.HasPrefix(err.Error(), "sandbox: start the box: ") {
		t.Skipf("the init cannot run here: %v", err)
	}
	if want := "sandbox: scope root " + link + " resolves to " + in; err.Error() != want {
		t.Errorf("Start = %q, want %q", err, want)
	}
	if _, statErr := os.Stat(filepath.Join(in, "written-from-cwd")); !errors.Is(statErr, os.ErrNotExist) {
		t.Errorf("the box failed (%v) yet the command ran", err)
	}
}

// A scope the box cannot hold is refused before anything starts.
func TestStartRefusesAnInvalidScope(t *testing.T) {
	cmd := exec.Command("/bin/true")
	err := Start(cmd, Scope{ReadOnly: []string{"relative"}})
	var box *BoxError
	if !errors.As(err, &box) || !strings.Contains(err.Error(), `"relative" is not an absolute, clean path`) {
		t.Fatalf("Start = %v, want a *BoxError naming the root", err)
	}
	if cmd.Process != nil || len(cmd.ExtraFiles) != 0 {
		t.Errorf("Start started something or left a pipe on a refused scope: process %v, extra files %d", cmd.Process, len(cmd.ExtraFiles))
	}
}

// A command exec.Command could not resolve fails as cmd.Start would fail it, not as a box failure.
func TestStartReturnsTheLookupError(t *testing.T) {
	cmd := exec.Command("kubecoder-no-such-command")
	err := Start(cmd, Scope{})
	var box *BoxError
	if !errors.Is(err, exec.ErrNotFound) || errors.As(err, &box) {
		t.Fatalf("Start = %v, want exec.ErrNotFound", err)
	}
}

// prepare re-points cmd at the init: the worker binary under InitName in a fresh user and mount
// namespace mapping the caller's ids to themselves, CAP_SYS_ADMIN held across the exec, the status
// pipe appended after the caller's own extra files, the working directory passed to the init instead
// of entered before it, and the caller's own SysProcAttr fields kept.
func TestPrepare(t *testing.T) {
	extra, err := os.Open(os.DevNull)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = extra.Close() })
	cmd := exec.Command("/usr/bin/env", "-0")
	cmd.Dir = "sub"
	cmd.ExtraFiles = []*os.File{extra}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	scope := Scope{Writable: []string{"/home/ubuntu", "/tmp"}, ReadOnly: []string{"/work/repo"}}

	status, err := prepare(cmd, scope, 1000, 1001)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = status.Close(); _ = cmd.ExtraFiles[1].Close() })

	self, _ := os.Executable()
	if cmd.Path != self {
		t.Errorf("Path = %q, want the running binary %q", cmd.Path, self)
	}
	wd, _ := os.Getwd()
	wantArgs := []string{
		InitName, "--status-fd=4", "--rw=/home/ubuntu", "--rw=/tmp", "--ro=/work/repo",
		"--dir=" + filepath.Join(wd, "sub"), "--", "/usr/bin/env", "/usr/bin/env", "-0",
	}
	if !slices.Equal(cmd.Args, wantArgs) {
		t.Errorf("Args = %q, want %q", cmd.Args, wantArgs)
	}
	if cmd.Dir != "" {
		t.Errorf("Dir = %q, want empty: the init enters the directory after the mounts", cmd.Dir)
	}
	if len(cmd.ExtraFiles) != 2 || cmd.ExtraFiles[0] != extra {
		t.Errorf("ExtraFiles = %v, want the caller's file then the status pipe", cmd.ExtraFiles)
	}
	attr := cmd.SysProcAttr
	if !attr.Setpgid {
		t.Error("the caller's Setpgid was lost")
	}
	if attr.Cloneflags&(syscall.CLONE_NEWUSER|syscall.CLONE_NEWNS) != syscall.CLONE_NEWUSER|syscall.CLONE_NEWNS {
		t.Errorf("Cloneflags = %#x, want CLONE_NEWUSER|CLONE_NEWNS", attr.Cloneflags)
	}
	if attr.Cloneflags&(syscall.CLONE_NEWNET|syscall.CLONE_NEWPID) != 0 {
		t.Errorf("Cloneflags = %#x: the box takes no network or PID namespace", attr.Cloneflags)
	}
	if want := []syscall.SysProcIDMap{{ContainerID: 1000, HostID: 1000, Size: 1}}; !slices.Equal(attr.UidMappings, want) {
		t.Errorf("UidMappings = %+v, want %+v", attr.UidMappings, want)
	}
	if want := []syscall.SysProcIDMap{{ContainerID: 1001, HostID: 1001, Size: 1}}; !slices.Equal(attr.GidMappings, want) {
		t.Errorf("GidMappings = %+v, want %+v", attr.GidMappings, want)
	}
	if attr.GidMappingsEnableSetgroups {
		t.Error("GidMappingsEnableSetgroups is set; an unprivileged gid map needs setgroups denied")
	}
	if !slices.Equal(attr.AmbientCaps, []uintptr{unix.CAP_SYS_ADMIN}) {
		t.Errorf("AmbientCaps = %v, want CAP_SYS_ADMIN alone", attr.AmbientCaps)
	}
}

// The box runs its command as its caller's uid, never as root.
func TestPrepareRefusesARootCaller(t *testing.T) {
	cmd := exec.Command("/bin/true")
	_, err := prepare(cmd, Scope{}, 0, 0)
	var box *BoxError
	if !errors.As(err, &box) || !strings.Contains(err.Error(), "the caller is root") {
		t.Fatalf("prepare = %v, want a *BoxError naming the root caller", err)
	}
}

// What initArgv composes parseInitArgs reads back, an argv that carries `--` and flag-like words
// included.
func TestInitArgvRoundTrip(t *testing.T) {
	scope := Scope{Writable: []string{"/home/ubuntu", "/work/with space"}, ReadOnly: []string{"/work/repo"}}
	argv := []string{"claude", "--print", "--", "-x", "--rw=/etc"}
	args := initArgv(5, scope, "/work/repo", "/home/ubuntu/.local/bin/claude", argv)
	if args[0] != InitName {
		t.Fatalf("argv[0] = %q, want %q", args[0], InitName)
	}
	inv, err := parseInitArgs(args[1:])
	if err != nil {
		t.Fatal(err)
	}
	if inv.statusFD != 5 || inv.dir != "/work/repo" || inv.path != "/home/ubuntu/.local/bin/claude" {
		t.Errorf("parsed fd %d, dir %q, path %q", inv.statusFD, inv.dir, inv.path)
	}
	if !slices.Equal(inv.argv, argv) {
		t.Errorf("argv = %q, want %q", inv.argv, argv)
	}
	if !slices.Equal(inv.scope.Writable, scope.Writable) || !slices.Equal(inv.scope.ReadOnly, scope.ReadOnly) {
		t.Errorf("scope = %+v, want %+v", inv.scope, scope)
	}
}

func TestParseInitArgsRefusesAnIncompleteCommandLine(t *testing.T) {
	cases := []struct {
		name    string
		args    []string
		wantErr string
	}{
		{"no status descriptor", []string{"--dir=/w", "--", "/bin/true", "true"}, "no --status-fd"},
		{"a relative directory", []string{"--status-fd=3", "--dir=w", "--", "/bin/true", "true"}, `--dir "w" is not an absolute path`},
		{"no command", []string{"--status-fd=3", "--dir=/w", "--", "/bin/true"}, "no command"},
		{"an unknown flag", []string{"--status-fd=3", "--bogus", "--dir=/w", "--", "/bin/true", "true"}, "bogus"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := parseInitArgs(c.args)
			if err == nil || !strings.Contains(err.Error(), c.wantErr) {
				t.Fatalf("parseInitArgs = %v, want an error containing %q", err, c.wantErr)
			}
		})
	}
}

// Run by hand without a status descriptor, the init prints its failure to stderr; the command never
// runs.
func TestRunInitPrintsAMalformedCommandLine(t *testing.T) {
	var stderr bytes.Buffer
	if code := RunInit([]string{"--dir=/w"}, &stderr); code != exitBoxFailed {
		t.Errorf("RunInit exit = %d, want %d", code, exitBoxFailed)
	}
	if got := stderr.String(); !strings.Contains(got, InitName+": no --status-fd") {
		t.Errorf("stderr = %q, want the failure named", got)
	}
}

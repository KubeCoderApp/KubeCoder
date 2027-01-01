package execsock

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// TestMain lets this test binary stand in for the worker binary twice: as the box's init, since a boxed
// request makes the daemon re-exec its own executable under sandbox.InitName, and as the build daemon,
// which newBuildDaemonProcess starts as a process of its own.
func TestMain(m *testing.M) {
	switch filepath.Base(os.Args[0]) {
	case sandbox.InitName:
		os.Exit(sandbox.RunInit(os.Args[1:], os.Stderr))
	case buildDaemonArgv0:
		if err := serveBuilds(os.Getenv(kanikoRootVar), os.Args[1], os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		os.Exit(0)
	}
	os.Exit(m.Run())
}

// realDir is a fresh directory by the path the box sees, its symlinks resolved.
func realDir(t *testing.T) string {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return dir
}

// startCaptured starts cmd on the daemon at path with pipes for its stdio and, once it is running,
// drains both streams and waits for its status. The start error is returned, not failed on.
func startCaptured(t *testing.T, path string, cmd Command) (result, error) {
	t.Helper()
	stdin := devNull(t)
	outR, outW, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	errR, errW, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = outR.Close(); _ = errR.Close() }()
	cmd.Stdin, cmd.Stdout, cmd.Stderr = stdin, outW, errW
	sess, startErr := Start(path, cmd)
	_ = outW.Close()
	_ = errW.Close()
	if startErr != nil {
		return result{}, startErr
	}
	errOut := make(chan []byte, 1)
	go func() { b, _ := io.ReadAll(errR); errOut <- b }()
	out, _ := io.ReadAll(outR)
	st, err := sess.Wait()
	if err != nil {
		t.Fatalf("Wait: %v", err)
	}
	return result{stdout: string(out), stderr: string(<-errOut), status: st}, nil
}

// assertNotWritten fails when any of files exists: the command ran.
func assertNotWritten(t *testing.T, why error, files ...string) {
	t.Helper()
	for _, f := range files {
		if _, err := os.Stat(f); !errors.Is(err, os.ErrNotExist) {
			t.Errorf("the request was refused (%v) yet %s exists: the command ran", why, f)
		}
	}
}

// A request carrying a scope runs its command boxed or not at all. Where the box can be built (an env
// pod under the kubecoder-sandbox profile) the command writes its working directory, a writable
// root, is refused outside the scope, and runs in a mount namespace other than the daemon's; a root
// this container has nothing at is left out rather than failing the box. Where it cannot be built
// the daemon refuses the request with the box's own failure, and nothing was written.
func TestBoxedRequestRunsInsideTheBoxOrNotAtAll(t *testing.T) {
	in, out := realDir(t), realDir(t)
	absent := filepath.Join(realDir(t), "absent")
	ownNS, err := os.Readlink("/proc/self/ns/mnt")
	if err != nil {
		t.Fatal(err)
	}

	got, err := startCaptured(t, newDaemon(t), Command{
		Argv:    []string{"sh", "-c", `touch written-in; touch "$1/written-out"; readlink /proc/self/ns/mnt`, "sh", out},
		Dir:     in,
		Sandbox: &sandbox.Scope{Writable: []string{in, absent}},
	})
	if err != nil {
		assertFailure(t, err, FailSetup)
		if !strings.HasPrefix(err.Error(), "sandbox: ") || strings.Contains(err.Error(), absent) {
			t.Errorf("refusal = %q, want the box's own failure, not one about the absent root", err)
		}
		assertNotWritten(t, err, filepath.Join(in, "written-in"), filepath.Join(out, "written-out"))
		t.Logf("the box cannot be built here, and the daemon refused: %v", err)
		return
	}
	if _, err := os.Stat(filepath.Join(in, "written-in")); err != nil {
		t.Errorf("the write into the working directory, a writable root, failed: %v; stderr %q", err, got.stderr)
	}
	if _, err := os.Stat(filepath.Join(out, "written-out")); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("the write outside the scope landed (%v)", err)
	}
	if !strings.Contains(got.stderr, "Read-only file system") {
		t.Errorf("stderr = %q, want the write outside the scope refused read-only", got.stderr)
	}
	if ns := strings.TrimSpace(got.stdout); ns == "" || ns == ownNS {
		t.Errorf("the command ran in mount namespace %q, want one other than the daemon's %s", ns, ownNS)
	}
}

// A terminal command takes the same path into the box: boxed or not at all.
func TestBoxedTerminalRequestRunsInsideTheBoxOrNotAtAll(t *testing.T) {
	in := realDir(t)
	ownNS, err := os.Readlink("/proc/self/ns/mnt")
	if err != nil {
		t.Fatal(err)
	}
	sess, err := Start(newDaemon(t), Command{
		Argv:    []string{"sh", "-c", "touch written-in; readlink /proc/self/ns/mnt"},
		Dir:     in,
		TTY:     true,
		Sandbox: &sandbox.Scope{Writable: []string{in}},
	})
	if err != nil {
		assertFailure(t, err, FailSetup)
		if !strings.HasPrefix(err.Error(), "sandbox: ") {
			t.Errorf("refusal = %q, want the box's own failure", err)
		}
		assertNotWritten(t, err, filepath.Join(in, "written-in"))
		return
	}
	var got []byte
	buf := make([]byte, 4096)
	for {
		n, err := sess.PTY().Read(buf)
		got = append(got, buf[:n]...)
		if err != nil {
			break
		}
	}
	if _, err := sess.Wait(); err != nil {
		t.Fatalf("Wait: %v", err)
	}
	_ = sess.Close()
	if ns := strings.TrimSpace(string(got)); ns == "" || ns == ownNS {
		t.Errorf("the terminal command ran in mount namespace %q, want one other than the daemon's %s", ns, ownNS)
	}
}

// A box that cannot be built refuses the command as a SETUP failure naming why, and the command never
// runs. A root that resolves elsewhere fails whatever the host allows: refused as a root caller,
// failed at the clone, or refused by the init's first step.
func TestBoxThatCannotBeBuiltRefusesTheCommand(t *testing.T) {
	in, out := realDir(t), realDir(t)
	link := filepath.Join(out, "link")
	if err := os.Symlink(in, link); err != nil {
		t.Fatal(err)
	}
	for _, tty := range []bool{false, true} {
		cmd := Command{
			Argv:    []string{"sh", "-c", "touch written-in"},
			Dir:     in,
			TTY:     tty,
			Sandbox: &sandbox.Scope{Writable: []string{in, link}},
		}
		var err error
		if tty {
			_, err = Start(newDaemon(t), cmd)
		} else {
			_, err = startCaptured(t, newDaemon(t), cmd)
		}
		assertFailure(t, err, FailSetup)
		if !strings.HasPrefix(err.Error(), "sandbox: ") {
			t.Errorf("tty=%v: refusal = %q, want the box's own failure", tty, err)
		}
		assertNotWritten(t, err, filepath.Join(in, "written-in"))
	}
}

// A scope the box cannot hold is a malformed request: refused as a setup failure before any box is
// attempted, and before the roots are filtered, which would otherwise drop a relative root this
// container has nothing at.
func TestBoxedRequestWithAnInvalidScopeIsASetupFailure(t *testing.T) {
	in := realDir(t)
	for _, scope := range []sandbox.Scope{
		{Writable: []string{"relative-not-there"}},
		{Writable: []string{in}, ReadOnly: []string{in}},
	} {
		_, err := startCaptured(t, newDaemon(t), Command{
			Argv:    []string{"sh", "-c", "touch written-in"},
			Dir:     in,
			Sandbox: &scope,
		})
		assertFailure(t, err, FailSetup)
		if !strings.Contains(err.Error(), "invalid sandbox scope") {
			t.Errorf("refusal = %q, want it to name the invalid scope", err)
		}
		assertNotWritten(t, err, filepath.Join(in, "written-in"))
	}
}

// A boxed request's missing working directory keeps the class it has unboxed: a start failure.
func TestBoxedRequestWithAMissingWorkingDirectoryIsAStartFailure(t *testing.T) {
	in := realDir(t)
	_, err := startCaptured(t, newDaemon(t), Command{
		Argv:    []string{"pwd"},
		Dir:     filepath.Join(in, "not-there"),
		Sandbox: &sandbox.Scope{Writable: []string{in}},
	})
	assertFailure(t, err, FailStart)
}

// The image builder's daemon ignores the scope: a build whose request carries one, even one the box
// would refuse, runs as any other build.
func TestBuildIgnoresTheSandboxScope(t *testing.T) {
	sock := newBuildDaemon(t, newFakeKaniko(t), nil)
	got := run(t, sock, Command{Argv: []string{"--no-push"}, Sandbox: &sandbox.Scope{Writable: []string{"relative"}}}, "")
	if got.status != (Status{}) {
		t.Errorf("the build reported %+v, want a clean exit; stderr %q", got.status, got.stderr)
	}
}

// The scope crosses as one field of the request and is absent from a request without one, so an
// unboxed request's message is the one it was before the field existed.
func TestRequestCarriesItsSandboxScope(t *testing.T) {
	for _, scope := range []*sandbox.Scope{nil, {Writable: []string{"/home/coder", "/tmp"}, ReadOnly: []string{"/work/repo"}}} {
		client, server := connPair(t)
		if err := writeFrame(client, Request{Argv: []string{"true"}, Sandbox: scope}, nil); err != nil {
			t.Fatalf("writeFrame: %v", err)
		}
		var got Request
		if _, err := readFrame(server, &got); err != nil {
			t.Fatalf("readFrame: %v", err)
		}
		switch {
		case scope == nil && got.Sandbox != nil:
			t.Errorf("a request without a scope decoded with %+v", got.Sandbox)
		case scope != nil && (got.Sandbox == nil || !slices.Equal(got.Sandbox.Writable, scope.Writable) || !slices.Equal(got.Sandbox.ReadOnly, scope.ReadOnly)):
			t.Errorf("decoded scope %+v, want %+v", got.Sandbox, scope)
		}
	}
	client, server := connPair(t)
	if err := writeFrame(client, Request{Argv: []string{"true"}}, nil); err != nil {
		t.Fatalf("writeFrame: %v", err)
	}
	var raw map[string]any
	if _, err := readFrame(server, &raw); err != nil {
		t.Fatalf("readFrame: %v", err)
	}
	if _, ok := raw["sandbox"]; ok {
		t.Errorf("an unboxed request carries a sandbox key: %v", raw)
	}
}

// A root the container has nothing at is left out of the scope, writable and read-only alike; a root
// with anything at its path — a file, a dangling symlink — stays, for the box to refuse.
func TestInContainerLeavesOutTheRootsThisContainerLacks(t *testing.T) {
	dir := realDir(t)
	file := filepath.Join(dir, "file")
	if err := os.WriteFile(file, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	dangling := filepath.Join(dir, "dangling")
	if err := os.Symlink(filepath.Join(dir, "nowhere"), dangling); err != nil {
		t.Fatal(err)
	}
	absent := filepath.Join(dir, "absent")

	got := inContainer(sandbox.Scope{
		Writable: []string{dir, absent, file, filepath.Join(absent, "deeper")},
		ReadOnly: []string{dangling, filepath.Join(dir, "absent-ro")},
	})
	if want := []string{dir, file}; !slices.Equal(got.Writable, want) {
		t.Errorf("writable roots = %v, want %v", got.Writable, want)
	}
	if want := []string{dangling}; !slices.Equal(got.ReadOnly, want) {
		t.Errorf("read-only roots = %v, want %v", got.ReadOnly, want)
	}
}

// A boxed command carries the scope it was boxed in, as the request sent it, in its environment: the
// mirror never forwards sandbox.ScopeEnvVar, and a `cexec` the command issues reads it there to box
// its own target. An unboxed command carries none.
func TestBoxedCommandCarriesItsScope(t *testing.T) {
	scope := &sandbox.Scope{Writable: []string{"/work/repo", "/absent"}, ReadOnly: []string{"/work"}}
	s := &Server{binDir: "/opt/kubecoder/bin"}
	req := Request{Argv: []string{"true"}, Env: []string{"FOO=bar"}, Sandbox: scope}

	var carried []string
	for _, kv := range s.commandEnv(req, true) {
		if value, ok := strings.CutPrefix(kv, sandbox.ScopeEnvVar+"="); ok {
			carried = append(carried, value)
		}
	}
	if len(carried) != 1 {
		t.Fatalf("a boxed command carries %d %s entries, want one", len(carried), sandbox.ScopeEnvVar)
	}
	var got sandbox.Scope
	if err := json.Unmarshal([]byte(carried[0]), &got); err != nil {
		t.Fatalf("%s=%s does not hold a scope: %v", sandbox.ScopeEnvVar, carried[0], err)
	}
	if !slices.Equal(got.Writable, scope.Writable) || !slices.Equal(got.ReadOnly, scope.ReadOnly) {
		t.Errorf("the command carries scope %+v, want the request's %+v", got, *scope)
	}

	for _, kv := range s.commandEnv(req, false) {
		if strings.HasPrefix(kv, sandbox.ScopeEnvVar+"=") {
			t.Errorf("an unboxed command carries %s", kv)
		}
	}
}

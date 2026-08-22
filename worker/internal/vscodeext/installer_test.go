package vscodeext

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
)

// installDeadline bounds the wait for the real Run loop's first install. It only decides how long a
// wedged run takes to become a failure — the wait returns the instant the runner is called.
const installDeadline = 10 * time.Second

// fakeRunner is a recording wexec.Runner: the argv is asserted, no process is spawned (the module's
// subprocess pattern — docs/testing.md). It is lock-guarded because the Run-loop test drives it from
// the installer's own goroutine, and it publishes every spec on calls so that test waits on a
// handshake instead of sleeping.
type fakeRunner struct {
	mu    sync.Mutex
	specs []wexec.Spec
	err   error
	calls chan wexec.Spec
}

func newFakeRunner() *fakeRunner { return &fakeRunner{calls: make(chan wexec.Spec, 8)} }

func (r *fakeRunner) Run(spec wexec.Spec) (string, error) {
	r.mu.Lock()
	r.specs = append(r.specs, spec)
	err := r.err
	r.mu.Unlock()
	select {
	case r.calls <- spec:
	default:
	}
	return "", err
}

func (r *fakeRunner) setErr(err error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.err = err
}

func (r *fakeRunner) recorded() []wexec.Spec {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]wexec.Spec(nil), r.specs...)
}

// installerOver builds an Installer whose vsix carries the given content and whose home tier is
// home — the production wiring, with the executable seam pointed at a t.TempDir() layout. Passing
// the same home to a second call is how "the shipped vsix changed" is expressed: a new vsix arrives
// with a new pod, so it arrives with a new Installer.
func installerOver(t *testing.T, home, vsixContent string) (*Installer, *fakeRunner) {
	t.Helper()
	tmp := t.TempDir()
	share := filepath.Join(tmp, "share")
	if err := os.MkdirAll(share, 0o755); err != nil {
		t.Fatal(err)
	}
	if vsixContent != "" {
		if err := os.WriteFile(filepath.Join(share, "extension.vsix"), []byte(vsixContent), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	setExecutable(t, func() (string, error) { return filepath.Join(tmp, "bin", "worker"), nil })
	runner := newFakeRunner()
	return NewInstaller(&config.Config{Home: home}, runner), runner
}

// fabricateServer creates a VS Code server tree under the home tier at the given path relative to
// ~/.vscode-server, and returns its `code-server` entry point.
func fabricateServer(t *testing.T, home, rel string) string {
	t.Helper()
	bin := filepath.Join(home, config.VscodeRemoteDirname, filepath.FromSlash(rel), "bin")
	if err := os.MkdirAll(bin, 0o755); err != nil {
		t.Fatal(err)
	}
	server := filepath.Join(bin, "code-server")
	if err := os.WriteFile(server, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	return server
}

// assertInstalls asserts the recorded argv is exactly one `--install-extension --force` call per
// expected server, in order.
func assertInstalls(t *testing.T, runner *fakeRunner, vsix string, servers ...string) {
	t.Helper()
	specs := runner.recorded()
	if len(specs) != len(servers) {
		t.Fatalf("ran %d commands, want %d: %v", len(specs), len(servers), specs)
	}
	for i, server := range servers {
		want := []string{server, "--install-extension", vsix, "--force"}
		got := specs[i].Args
		if len(got) != len(want) {
			t.Fatalf("argv[%d] = %v, want %v", i, got, want)
		}
		for j := range want {
			if got[j] != want[j] {
				t.Fatalf("argv[%d] = %v, want %v", i, got, want)
			}
		}
		if specs[i].Shell {
			t.Fatalf("argv[%d] ran through a shell; the install is a plain exec", i)
		}
	}
}

// A server that has newly appeared gets the shipped vsix installed into it, and a second pass over
// the same server costs nothing — the stamp, not the install, is what a re-run reads.
func TestInstallerInstallsIntoANewServerOnce(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	server := fabricateServer(t, home, "cli/servers/Stable-abc123/server")

	inst.installAll()
	assertInstalls(t, runner, inst.vsix, server)

	inst.installAll()
	assertInstalls(t, runner, inst.vsix, server)
}

// The legacy per-commit layout is found by the same pass.
func TestInstallerInstallsIntoTheLegacyLayout(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	server := fabricateServer(t, home, "bin/9f8e7d6c5b4a")

	inst.installAll()
	assertInstalls(t, runner, inst.vsix, server)
}

// A deploy shipping a different vsix reinstalls into a server that already carries the old one: the
// stamp records the vsix's digest, not merely that something was installed.
func TestInstallerReinstallsWhenTheVsixChanges(t *testing.T) {
	home := t.TempDir()
	first, firstRunner := installerOver(t, home, "PK\x03\x04 vsix one")
	server := fabricateServer(t, home, "cli/servers/Stable-abc123/server")
	first.installAll()
	assertInstalls(t, firstRunner, first.vsix, server)

	second, secondRunner := installerOver(t, home, "PK\x03\x04 vsix TWO")
	second.installAll()
	assertInstalls(t, secondRunner, second.vsix, server)

	// And the new vsix is now the stamped one, so it too installs only once.
	second.installAll()
	assertInstalls(t, secondRunner, second.vsix, server)
}

// A failed install leaves no stamp, so the next pass retries it — the case of a server tree still
// being unpacked when the pass ran.
func TestInstallerRetriesAfterAFailedInstall(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	server := fabricateServer(t, home, "cli/servers/Stable-abc123/server")
	runner.setErr(errors.New("command failed: code-server"))

	inst.installAll()
	assertInstalls(t, runner, inst.vsix, server)
	if _, err := os.Stat(filepath.Join(filepath.Dir(filepath.Dir(server)), stampFile)); !os.IsNotExist(err) {
		t.Fatalf("a failed install left a stamp behind (stat err = %v)", err)
	}

	runner.setErr(nil)
	inst.installAll()
	assertInstalls(t, runner, inst.vsix, server, server)

	inst.installAll()
	assertInstalls(t, runner, inst.vsix, server, server)
}

// An env whose home tier holds no Remote server — every env until a client connects — installs
// nothing.
func TestInstallerIgnoresAnEmptyHomeTier(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")

	inst.installAll()
	assertInstalls(t, runner, inst.vsix)
}

// A dev `go build` ships no vsix, so Run returns at once rather than looping over an install of
// nothing.
func TestInstallerRunReturnsWithoutAVsix(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "")
	fabricateServer(t, home, "cli/servers/Stable-abc123/server")

	done := make(chan struct{})
	go func() {
		inst.Run(context.Background())
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(installDeadline):
		t.Fatal("Run did not return with no vsix present")
	}
	assertInstalls(t, runner, inst.vsix)
}

// Run installs before its first tick — a pod that comes back to a server the home tier kept does not
// wait out an interval — and returns when its context is cancelled.
func TestInstallerRunInstallsBeforeTheFirstTick(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	server := fabricateServer(t, home, "cli/servers/Stable-abc123/server")

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		inst.Run(ctx)
		close(done)
	}()

	select {
	case spec := <-runner.calls:
		if spec.Args[0] != server {
			t.Fatalf("installed into %q, want %q", spec.Args[0], server)
		}
	case <-done:
		t.Fatal("Run returned without installing")
	case <-time.After(installDeadline):
		t.Fatal("Run did not install before its first tick")
	}

	cancel()
	select {
	case <-done:
	case <-time.After(installDeadline):
		t.Fatal("Run did not return on context cancellation")
	}
}

package vscodeext

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
)

// installDeadline bounds the wait for the real Run loop's return. It only decides how long a wedged
// run takes to become a failure — the wait returns the instant Run comes back.
const installDeadline = 10 * time.Second

// settleWindow is how long a "nothing happens" assertion watches an installer whose interval is a
// millisecond: a hundred-odd polls, so a pass that was going to install has had every chance to.
const settleWindow = 100 * time.Millisecond

// fakeRunner is a recording wexec.Runner: the argv is asserted, no process is spawned (the module's
// subprocess pattern — docs/testing.md). It is lock-guarded because the Run-loop tests drive it from
// the installer's own goroutine.
type fakeRunner struct {
	mu    sync.Mutex
	specs []wexec.Spec
	err   error
}

func newFakeRunner() *fakeRunner { return &fakeRunner{} }

func (r *fakeRunner) Run(spec wexec.Spec) (string, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.specs = append(r.specs, spec)
	return "", r.err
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
// home, its CLI data dir set as the controller composes every env pod — the production wiring, with
// the executable seam pointed at a t.TempDir() layout and the poll cadence shortened so a test that
// waits for a tree to appear finishes in milliseconds. Passing the same home to a second call is how
// a later pod is expressed: a pod arrives with a new Installer over the home tier the previous one
// left behind.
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
	inst := NewInstaller(&config.Config{Home: home, VscodeDataDir: cliData(home)}, runner)
	inst.interval = time.Millisecond
	return inst, runner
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

// cliData is the CLI data dir of the home tier installerOver composes.
func cliData(home string) string { return filepath.Join(home, ".vscode-cli-data") }

// fabricateRelease creates an editor release under the CLI data dir's serve-web/ folder, named name
// — a bare commit, or one with the `.staging-<uuid>` suffix a download mid-unpack carries — and
// returns its `code-server` entry point.
func fabricateRelease(t *testing.T, home, name string) string {
	t.Helper()
	server := filepath.Join(cliData(home), config.ServeWebDirname, name, "bin", "code-server")
	if err := os.MkdirAll(filepath.Dir(server), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(server, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	return server
}

// writeLru plants the CLI's recency index with the given raw body, creating cli/servers/ if no server
// tree has made it yet.
func writeLru(t *testing.T, home, body string) {
	t.Helper()
	path := filepath.Join(home, config.VscodeRemoteDirname, lruPath)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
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

// runInBackground starts Run and returns a channel closed when it returns.
func runInBackground(ctx context.Context, inst *Installer) chan struct{} {
	done := make(chan struct{})
	go func() {
		defer close(done)
		inst.Run(ctx)
	}()
	return done
}

// awaitReturn waits for Run to come back — the "one attempt per pod, then stop" half of every Run
// assertion here.
func awaitReturn(t *testing.T, done chan struct{}, why string) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(installDeadline):
		t.Fatalf("Run did not return %s", why)
	}
}

// Run installs the shipped vsix through the server the home tier already holds, without waiting out
// an interval, and then returns: one attempt per pod, and no tick after it.
func TestInstallerInstallsOncePerPod(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	server := fabricateServer(t, home, "cli/servers/Stable-abc123/server")

	awaitReturn(t, runInBackground(context.Background(), inst), "after installing")
	assertInstalls(t, runner, inst.vsix, server)

	// The pod's attempt is spent: a run that kept ticking would install again over the same tree.
	time.Sleep(settleWindow)
	assertInstalls(t, runner, inst.vsix, server)
}

// The legacy per-commit layout is an install target like the CLI-managed one.
func TestInstallerInstallsIntoTheLegacyLayout(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	server := fabricateServer(t, home, "bin/9f8e7d6c5b4a")

	awaitReturn(t, runInBackground(context.Background(), inst), "after installing")
	assertInstalls(t, runner, inst.vsix, server)
}

// The editor's release is an install target like a Remote-SSH server, and one install through it,
// succeeded or failed, spends the pod's attempt.
func TestInstallerInstallsThroughTheEditorsRelease(t *testing.T) {
	for _, tc := range []struct {
		name string
		err  error
	}{
		{"succeeded", nil},
		{"failed", errors.New("command failed: code-server")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			home := t.TempDir()
			inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
			server := fabricateRelease(t, home, commit("a"))
			runner.setErr(tc.err)

			awaitReturn(t, runInBackground(context.Background(), inst), "after installing")
			time.Sleep(settleWindow)
			assertInstalls(t, runner, inst.vsix, server)
		})
	}
}

// A pod whose editor has never been opened waits: the editor downloads its release on its first
// open, and the install goes through it on the poll that first sees it finished, never through the
// half-unpacked release before it.
func TestInstallerWaitsForTheEditorsFirstRelease(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	fabricateRelease(t, home, commit("a")+".staging-f45dde1a-7943-462f-b656-fc48d8fe1df4")

	done := runInBackground(context.Background(), inst)
	time.Sleep(settleWindow)
	assertInstalls(t, runner, inst.vsix)

	server := fabricateRelease(t, home, commit("a"))
	awaitReturn(t, done, "after the release was unpacked")
	assertInstalls(t, runner, inst.vsix, server)
}

// Among the editor's releases the attempt goes through the one the editor's own lru.json names first.
func TestInstallerInstallsThroughTheEditorsNewestRelease(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	fabricateRelease(t, home, commit("a"))
	newest := fabricateRelease(t, home, commit("b"))
	writeFile(t, filepath.Join(cliData(home), config.ServeWebDirname, "lru.json"), lruOf(commit("b"), commit("a")))

	awaitReturn(t, runInBackground(context.Background(), inst), "after installing")
	assertInstalls(t, runner, inst.vsix, newest)
}

// With servers in both roots the attempt goes through the Remote server root's: every server under
// the home reads the one extensions dir, so one install serves both.
func TestInstallerLooksInTheRemoteRootFirst(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	fabricateRelease(t, home, commit("a"))
	remote := fabricateServer(t, home, "cli/servers/Stable-abc123/server")

	awaitReturn(t, runInBackground(context.Background(), inst), "after installing")
	assertInstalls(t, runner, inst.vsix, remote)
}

// A failed install still spends the pod's attempt — one attempt per pod, success or not, with an
// environment restart as the way to retry it.
func TestInstallerSpendsItsAttemptOnAFailedInstall(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	server := fabricateServer(t, home, "cli/servers/Stable-abc123/server")
	runner.setErr(errors.New("command failed: code-server"))

	awaitReturn(t, runInBackground(context.Background(), inst), "after a failed install")
	time.Sleep(settleWindow)
	assertInstalls(t, runner, inst.vsix, server)
}

// A pod that comes up before any client has connected waits: the home tier holds no server, and the
// install happens on the poll that first sees one.
func TestInstallerWaitsForAServerToAppear(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")

	done := runInBackground(context.Background(), inst)
	time.Sleep(settleWindow)
	assertInstalls(t, runner, inst.vsix)

	server := fabricateServer(t, home, "cli/servers/Stable-abc123/server")
	awaitReturn(t, done, "after the server appeared")
	assertInstalls(t, runner, inst.vsix, server)
}

// stagingForms are the two suffixes a download in flight carries: the legacy `.staging` of CLIs
// before 1.137 and the `.staging-<uuid>` of 1.137 and later.
var stagingForms = []string{".staging", ".staging-3f2a9c1e-8b4d-4e6f-a0b1-c2d3e4f5a6b7"}

// A home tier whose only trees are downloads in flight keeps waiting for a real one rather than
// spending the pod's attempt on a staging tree the CLI is still unpacking.
func TestInstallerWaitsOutADownloadInFlight(t *testing.T) {
	for _, form := range stagingForms {
		t.Run(form, func(t *testing.T) {
			home := t.TempDir()
			inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
			fabricateServer(t, home, "cli/servers/Stable-abc123"+form+"/server")

			done := runInBackground(context.Background(), inst)
			time.Sleep(settleWindow)
			assertInstalls(t, runner, inst.vsix)

			server := fabricateServer(t, home, "cli/servers/Stable-def456/server")
			awaitReturn(t, done, "after a real server appeared beside the staging one")
			assertInstalls(t, runner, inst.vsix, server)
		})
	}
}

// A staging tree is not the install target even when the CLI's recency index names it first.
func TestInstallerNeverPicksAStagingTree(t *testing.T) {
	for _, form := range stagingForms {
		t.Run(form, func(t *testing.T) {
			home := t.TempDir()
			inst, _ := installerOver(t, home, "PK\x03\x04 vsix one")
			fabricateServer(t, home, "cli/servers/Stable-bbb222"+form+"/server")
			real := fabricateServer(t, home, "cli/servers/Stable-aaa111/server")
			writeLru(t, home, `["Stable-bbb222`+form+`","Stable-aaa111"]`)

			if got := inst.pick(); got != real {
				t.Fatalf("pick() = %q, want the real tree %q", got, real)
			}
		})
	}
}

// The one staging test the installer and the store prune share: both forms name the tree they
// stage, and a finished tree or a name that merely contains `.staging` is no staging tree.
func TestStagedTree(t *testing.T) {
	cases := []struct {
		name    string
		tree    string
		staging bool
	}{
		{"Stable-abc123.staging", "Stable-abc123", true},
		{"Stable-abc123.staging-3f2a9c1e-8b4d-4e6f-a0b1-c2d3e4f5a6b7", "Stable-abc123", true},
		{"Stable-abc123", "", false},
		{"Stable-abc123.stagingx", "", false},
		{"lru.json", "", false},
	}
	for _, c := range cases {
		tree, staging := stagedTree(c.name)
		if tree != c.tree || staging != c.staging {
			t.Errorf("stagedTree(%q) = (%q, %v), want (%q, %v)", c.name, tree, staging, c.tree, c.staging)
		}
	}
}

// The attempt goes through the newest server, read from the CLI's own recency index — glob order is
// lexical by commit and carries no recency at all.
func TestInstallerInstallsThroughTheNewestServer(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
	fabricateServer(t, home, "cli/servers/Stable-aaa111/server")
	newest := fabricateServer(t, home, "cli/servers/Stable-bbb222/server")
	writeLru(t, home, `["Stable-bbb222","Stable-aaa111"]`)

	awaitReturn(t, runInBackground(context.Background(), inst), "after installing")
	assertInstalls(t, runner, inst.vsix, newest)
}

// lru.json is an undocumented VS Code internal, so it is a preference and never a gate: whatever it
// turns out to be, the pod still spends its attempt — on glob order.
func TestInstallerFallsBackToGlobOrderWithoutUsableRecency(t *testing.T) {
	for _, tc := range []struct {
		name string
		lru  func(t *testing.T, home string)
	}{
		{"absent", func(*testing.T, string) {}},
		{"unparseable", func(t *testing.T, home string) { writeLru(t, home, "{ not an array") }},
		{"a shape that is not a list of names", func(t *testing.T, home string) { writeLru(t, home, `{"servers":[]}`) }},
		{"naming no tree on disk", func(t *testing.T, home string) { writeLru(t, home, `["Stable-ccc333"]`) }},
		{"unreadable", func(t *testing.T, home string) {
			// A directory at the path, not a mode bit: a root test runner reads through a mode bit.
			if err := os.MkdirAll(filepath.Join(home, config.VscodeRemoteDirname, lruPath), 0o755); err != nil {
				t.Fatal(err)
			}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			home := t.TempDir()
			inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")
			first := fabricateServer(t, home, "cli/servers/Stable-aaa111/server")
			fabricateServer(t, home, "cli/servers/Stable-bbb222/server")
			tc.lru(t, home)

			awaitReturn(t, runInBackground(context.Background(), inst), "after installing")
			assertInstalls(t, runner, inst.vsix, first)
		})
	}
}

// Nothing persistent guards the install: a later pod over the same home tier installs again, through a
// Remote-SSH server or an editor release kept from before, which is what makes an environment restart
// the recovery from an extension removed on the VS Code side.
func TestInstallerInstallsAgainOnTheNextPod(t *testing.T) {
	for _, tc := range []struct {
		name  string
		plant func(t *testing.T, home string) string
	}{
		{"Remote-SSH server", func(t *testing.T, home string) string {
			return fabricateServer(t, home, "cli/servers/Stable-abc123/server")
		}},
		{"editor release", func(t *testing.T, home string) string { return fabricateRelease(t, home, commit("a")) }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			home := t.TempDir()
			first, firstRunner := installerOver(t, home, "PK\x03\x04 vsix one")
			server := tc.plant(t, home)
			awaitReturn(t, runInBackground(context.Background(), first), "after installing")
			assertInstalls(t, firstRunner, first.vsix, server)

			second, secondRunner := installerOver(t, home, "PK\x03\x04 vsix one")
			awaitReturn(t, runInBackground(context.Background(), second), "after installing on the next pod")
			assertInstalls(t, secondRunner, second.vsix, server)
		})
	}
}

// A dev `go build` ships no vsix, so Run returns at once rather than polling for an install of
// nothing.
func TestInstallerRunReturnsWithoutAVsix(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "")
	fabricateServer(t, home, "cli/servers/Stable-abc123/server")

	awaitReturn(t, runInBackground(context.Background(), inst), "with no vsix present")
	assertInstalls(t, runner, inst.vsix)
}

// A pod torn down before any client ever connected stops waiting: Run returns on cancellation of the
// shared background context.
func TestInstallerRunReturnsOnCancellation(t *testing.T) {
	home := t.TempDir()
	inst, runner := installerOver(t, home, "PK\x03\x04 vsix one")

	ctx, cancel := context.WithCancel(context.Background())
	done := runInBackground(ctx, inst)
	cancel()
	awaitReturn(t, done, "on context cancellation")
	assertInstalls(t, runner, inst.vsix)
}

// Every test above shortens the cadence, so this asserts the shipped one: main.go's installer polls
// the home tier's Remote server root, then the editor's release folder, on the ruled interval.
func TestNewInstallerCarriesTheProductionCadence(t *testing.T) {
	setExecutable(t, func() (string, error) { return "", errors.New("executable: not available") })
	home := t.TempDir()
	cfg := &config.Config{Home: home, VscodeDataDir: cliData(home)}
	runner := newFakeRunner()

	inst := NewInstaller(cfg, runner)

	if inst.interval != InstallInterval {
		t.Errorf("interval = %v, want InstallInterval (%v)", inst.interval, InstallInterval)
	}
	assertRoots(t, inst, cfg.VscodeRemoteDir(), cfg.ServeWebDir())
	if inst.run != runner {
		t.Error("NewInstaller does not hold the runner it was given")
	}
}

// With no CLI data dir set the CLI's own fallback is a folder of the shared home, so the installer
// looks in the Remote server root alone.
func TestNewInstallerLooksForNoReleaseWithoutACliDataDir(t *testing.T) {
	setExecutable(t, func() (string, error) { return "", errors.New("executable: not available") })
	cfg := &config.Config{Home: t.TempDir()}

	assertRoots(t, NewInstaller(cfg, newFakeRunner()), cfg.VscodeRemoteDir())
}

func assertRoots(t *testing.T, inst *Installer, want ...string) {
	t.Helper()
	var got []string
	for _, root := range inst.roots {
		got = append(got, root.dir)
	}
	if !slices.Equal(got, want) {
		t.Errorf("roots = %q, want %q", got, want)
	}
}

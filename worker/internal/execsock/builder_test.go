package execsock

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

// The builder is exercised against a REAL socket, a REAL child process and a REAL directory standing
// in for /kaniko. The stand-in executor is what makes the sweep provable without a cluster: it
// reports what it was handed at startup and then leaves behind exactly what kaniko leaves behind and
// `--cleanup` cannot reach — the unpacked context, a numeric stage directory, and the Dockerfile /
// Dockerfile.dockerignore pair the executor copies in on every build.
//
// It runs twice per request, once for the pre-build reset and once for the build itself, and tells
// them apart the way the daemon builds them: the reset reads a context off disk, every real build
// reads one off stdin. Each run traces its phase, and the reset copies the Dockerfile it was pointed
// at out to the parent, where the sweep cannot reach it. BUILD_STEP is shell the build runs, as a
// Dockerfile's RUN step would be.
const fakeExecutor = `#!/bin/sh
root=$(dirname "$0")
phase=build
for arg in "$@"; do
	case "$arg" in
	--context=dir://*) phase=reset ;;
	--dockerfile=*) dockerfile=${arg#--dockerfile=} ;;
	esac
done
echo "entries $(ls -A "$root" | tr '\n' ' ')"
echo "argv $*"
echo "cwd $(pwd -P)"
echo "path $PATH"
echo "$phase start" >> "$root/../trace"
if [ "$phase" = reset ] && [ -n "$RESET_HANG" ] && [ ! -e "$root/../reset-hung" ]; then
	: > "$root/../reset-hung"
	sleep 300
fi
sleep "${EXECUTOR_SLEEP:-0}"
if [ "$phase" = build ]; then
	eval "${BUILD_STEP:-}"
fi
echo "$phase end" >> "$root/../trace"
mkdir -p "$root/buildcontext/sub" "$root/1"
: > "$root/buildcontext/deleted-from-the-repo"
: > "$root/Dockerfile"
: > "$root/Dockerfile.dockerignore"
if [ "$phase" = reset ]; then
	cp "$dockerfile" "$root/../reset.Dockerfile"
	exit "${RESET_EXIT:-0}"
fi
exit "${EXECUTOR_EXIT:-0}"
`

// oneBuild is what the trace holds after one served request: the reset, then the build it precedes.
const oneBuild = "reset start\nreset end\nbuild start\nbuild end\n"

// bootEntries is what the fixture's kaniko root holds when the daemon starts — a stand-in for the
// stock image's own contents, siblings included, since the boot snapshot is whatever is there.
var bootEntries = []string{".docker", "executor", "ssl"}

// newFakeKaniko builds the kaniko root a builder is pointed at: the stand-in executor plus two of
// the image's own directories, in a directory whose PARENT holds the trace file (so the sweep, which
// is scoped to the root, cannot delete it).
func newFakeKaniko(t *testing.T) string {
	t.Helper()
	root := filepath.Join(t.TempDir(), "kaniko")
	for _, dir := range []string{filepath.Join(root, "ssl"), filepath.Join(root, ".docker")} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatalf("mkdir %s: %v", dir, err)
		}
	}
	if err := os.WriteFile(filepath.Join(root, executorName), []byte(fakeExecutor), 0o755); err != nil {
		t.Fatalf("write the stand-in executor: %v", err)
	}
	return root
}

// newBuildDaemon starts a builder-mode daemon over root and returns its socket path.
func newBuildDaemon(t *testing.T, root string, flags []string) string {
	t.Helper()
	builder, err := NewBuilder(root, flags)
	if err != nil {
		t.Fatalf("NewBuilder(%s): %v", root, err)
	}
	path := filepath.Join(t.TempDir(), "exec.sock")
	srv, err := Listen(path, WithBuilder(builder))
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

// runBuild sends one build request and returns what the executor reported.
func runBuild(t *testing.T, sock string, args ...string) result {
	t.Helper()
	return run(t, sock, Command{Argv: args}, "")
}

// reported returns the value of the executor's `<key> …` report line.
func reported(t *testing.T, out, key string) string {
	t.Helper()
	for _, line := range strings.Split(out, "\n") {
		if rest, ok := strings.CutPrefix(line, key+" "); ok {
			return strings.TrimSpace(rest)
		}
	}
	t.Fatalf("the executor reported no %q line; it said %q", key, out)
	return ""
}

// rootEntries is the sorted set of entries the executor found under the kaniko root when it started.
func rootEntries(t *testing.T, out string) []string {
	t.Helper()
	got := strings.Fields(reported(t, out, "entries"))
	slices.Sort(got)
	return got
}

// readTrace returns what the stand-in executor recorded, from the file in the PARENT of the swept
// root.
func readTrace(t *testing.T, root string) string {
	t.Helper()
	trace, err := os.ReadFile(filepath.Join(filepath.Dir(root), "trace"))
	if err != nil {
		t.Fatalf("read the build trace: %v", err)
	}
	return string(trace)
}

// The sweep is what keeps one build's residue out of the next one. Without it the second build finds
// the first one's unpacked context (tar extraction is additive, so a file deleted from the repo
// resurrects into the image), its numeric stage directory, and its Dockerfile.dockerignore — which
// would silently impose the previous build's exclusions on this build's `COPY .`.
func TestBuildSweepsWhatTheLastBuildLeftBehind(t *testing.T) {
	root := newFakeKaniko(t)
	sock := newBuildDaemon(t, root, nil)

	for i, got := range []result{runBuild(t, sock, "--no-push"), runBuild(t, sock, "--no-push")} {
		if entries := rootEntries(t, got.stdout); !slices.Equal(entries, bootEntries) {
			t.Errorf("build %d started with %v under the kaniko root, want the boot snapshot %v",
				i+1, entries, bootEntries)
		}
	}

	// The fixture really does leave residue behind, so the assertion above is not vacuous: these are
	// exactly the entries the second build would have been handed with no sweep.
	for _, name := range []string{"buildcontext", "1", "Dockerfile", "Dockerfile.dockerignore"} {
		if _, err := os.Stat(filepath.Join(root, name)); err != nil {
			t.Errorf("the last build left no %s behind (%v), so the sweep assertion proves nothing", name, err)
		}
	}
}

// Nothing may rely on kaniko's own `--cleanup`, which the executor runs on its way out: the sweep is
// a PRE-exec step and runs whether or not the build ahead of it reached an exit path at all.
func TestBuildSweepsAfterABuildThatFailed(t *testing.T) {
	root := newFakeKaniko(t)
	sock := newBuildDaemon(t, root, nil)

	failed := run(t, sock, Command{Argv: []string{"--no-push"}, Env: []string{"EXECUTOR_EXIT=9"}}, "")
	if failed.status != (Status{Code: 9}) {
		t.Fatalf("the first build reported %+v, want exit 9", failed.status)
	}
	if entries := rootEntries(t, runBuild(t, sock, "--no-push").stdout); !slices.Equal(entries, bootEntries) {
		t.Errorf("the build after a failed one started with %v, want the boot snapshot %v", entries, bootEntries)
	}
}

// The sweep is scoped to the kaniko root, and kaniko's own `--cleanup` runs on its success path
// only, so a build that failed part-way leaves extracted layers in the container ROOT that break the
// next build. Every build is therefore preceded by a throwaway build carrying `--cleanup`, and that
// reset runs BEFORE the sweep, because it stages its own Dockerfile and context under the swept root.
func TestBuildResetsTheRootBeforeItSweeps(t *testing.T) {
	root := newFakeKaniko(t)
	sock := newBuildDaemon(t, root, nil)

	got := runBuild(t, sock, "--no-push")

	if trace := readTrace(t, root); trace != oneBuild {
		t.Errorf("the request ran as %q, want %q", trace, oneBuild)
	}
	// The reset leaves residue of its own — the staged reset directory, plus everything the stand-in
	// executor writes — so a build that starts on the boot snapshot is a build whose sweep ran after it.
	if entries := rootEntries(t, got.stdout); !slices.Equal(entries, bootEntries) {
		t.Errorf("the build started with %v under the kaniko root, want the boot snapshot %v", entries, bootEntries)
	}
	// A zero-byte Dockerfile is refused by kaniko with "no build stages", so the reset is only a build
	// at all if the daemon staged a real one at the path it passed as --dockerfile.
	staged, err := os.ReadFile(filepath.Join(filepath.Dir(root), "reset.Dockerfile"))
	if err != nil {
		t.Fatalf("the reset ran with no Dockerfile where it said: %v", err)
	}
	if string(staged) != resetDockerfileBody {
		t.Errorf("the reset built %q, want %q", staged, resetDockerfileBody)
	}
}

// A failed reset says nothing about how far it got, and a root with residue in it is a root most
// builds still build on: the failure goes to the daemon's log and the build it precedes runs anyway.
func TestBuildRunsAfterAResetThatFailed(t *testing.T) {
	t.Setenv("RESET_EXIT", "9")
	root := newFakeKaniko(t)
	sock := newBuildDaemon(t, root, nil)

	got := runBuild(t, sock, "--no-push")

	if got.status != (Status{}) {
		t.Errorf("the build reported %+v after a failed reset, want a clean exit; stderr %q", got.status, got.stderr)
	}
	if trace := readTrace(t, root); trace != oneBuild {
		t.Errorf("the request ran as %q, want %q", trace, oneBuild)
	}
	if entries := rootEntries(t, got.stdout); !slices.Equal(entries, bootEntries) {
		t.Errorf("the build after a failed reset started with %v, want the boot snapshot %v", entries, bootEntries)
	}
}

// A reset that never returns holds the build slot, so the client that gave up on it has to take it
// down: its --timeout closes the connection, the daemon kills the reset's whole process group, and
// the next build gets the slot. The stand-in's first reset forks a `sleep` and waits on it, so killing
// only the executor would leave the sleep holding the reset's output pipe until resetWaitDelay — which
// the second build's deadline is shorter than.
func TestClientThatGivesUpOnAHungResetFreesTheSlot(t *testing.T) {
	t.Setenv("RESET_HANG", "1")
	root := newFakeKaniko(t)
	sock := newBuildDaemon(t, root, nil)

	stdio := devNull(t)
	_, err := Start(sock, Command{
		Argv:          []string{"--no-push"},
		Stdin:         stdio,
		Stdout:        stdio,
		Stderr:        stdio,
		StartDeadline: time.Now().Add(time.Second),
	})
	if !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("Start error = %v, want the wait on the hung reset to expire", err)
	}

	got := run(t, sock, Command{Argv: []string{"--no-push"}, StartDeadline: time.Now().Add(4 * time.Second)}, "")

	if got.status != (Status{}) {
		t.Errorf("the build after a hung reset reported %+v, want a clean exit; stderr %q", got.status, got.stderr)
	}
	// The abandoned request ran its reset and nothing past it: no build of the client that left.
	if trace := readTrace(t, root); trace != "reset start\n"+oneBuild {
		t.Errorf("the requests ran as %q, want the hung reset and then one whole build", trace)
	}
}

// The reset carries every flag it depends on itself. `--cleanup` rides the chart's executor flags
// today, but an empty list is legal there, so a reset that borrowed them would rest its guarantee on
// chart configuration; and it reads its context off disk, because the stdin the client passed belongs
// to the build that follows.
func TestResetArgvCarriesItsOwnFlags(t *testing.T) {
	want := []string{
		"/kaniko/executor",
		"--cleanup",
		"--no-push",
		"--context=dir:///kaniko/reset",
		"--dockerfile=/kaniko/reset/Dockerfile",
	}
	if argv := resetArgv(kanikoRoot); !slices.Equal(argv, want) {
		t.Errorf("resetArgv(%s) =\n  %v\nwant\n  %v", kanikoRoot, argv, want)
	}
}

// The boot snapshot is the keep-set, so everything the image shipped survives every sweep — the
// daemon cannot delete the executor it is about to run.
func TestBuildKeepsWhatTheImageShipped(t *testing.T) {
	root := newFakeKaniko(t)
	sock := newBuildDaemon(t, root, nil)

	runBuild(t, sock, "--no-push")
	entries, err := os.ReadDir(root)
	if err != nil {
		t.Fatalf("read %s: %v", root, err)
	}
	for _, name := range bootEntries {
		if !slices.ContainsFunc(entries, func(e os.DirEntry) bool { return e.Name() == name }) {
			t.Errorf("the sweep deleted %s, which the image shipped", name)
		}
	}
}

// The security half of the builder: the argv a client sends is not a command, it is the executor's
// ARGUMENTS. A socket any dev-container process can connect to therefore runs builds and nothing
// else — the chart's flags first, the client's arguments next, and the two flags the daemon owns
// last, where pflag's last-occurrence rule makes them unconditional.
func TestBuildRunsTheExecutorWhateverTheClientSent(t *testing.T) {
	root := newFakeKaniko(t)
	sock := newBuildDaemon(t, root, []string{"--cleanup", "--insecure-registry=registry:5000"})

	got := run(t, sock, Command{Argv: []string{"/bin/sh", "-c", "echo pwned", "--context", "/work/repo"}}, "")

	want := strings.Join([]string{
		"--cleanup", "--insecure-registry=registry:5000",
		"/bin/sh", "-c", "echo pwned", "--context", "/work/repo",
		"--context=" + stdinContext,
		"--dockerfile=" + filepath.Join(root, buildContextName, defaultDockerfile),
	}, " ")
	if argv := reported(t, got.stdout, "argv"); argv != want {
		t.Errorf("the executor ran with\n  %s\nwant\n  %s", argv, want)
	}
	if slices.Contains(strings.Split(got.stdout, "\n"), "pwned") {
		t.Error("the request's own argv ran as a command; every request must run the executor")
	}
}

// The request's working directory is discarded rather than honoured. The builder's whole mount
// namespace is the ImageVolume and the socket emptyDir, so a client that sent its own dev-container
// cwd — which is what the transport's only other client does — would fail every build in chdir; and a
// cwd the client chooses is a cwd a stale Dockerfile could be shadowed from. The build runs where the
// composer pinned the daemon.
func TestBuildIgnoresTheRequestsWorkingDirectory(t *testing.T) {
	root := newFakeKaniko(t)
	sock := newBuildDaemon(t, root, nil)
	daemonCwd, err := os.Getwd()
	if err != nil {
		t.Fatalf("Getwd: %v", err)
	}

	got := run(t, sock, Command{Argv: []string{"--no-push"}, Dir: filepath.Join(t.TempDir(), "not-there")}, "")

	if got.status != (Status{}) {
		t.Errorf("the build reported %+v, want a clean exit; stderr %q", got.status, got.stderr)
	}
	if cwd := reported(t, got.stdout, "cwd"); cwd != daemonCwd {
		t.Errorf("the build ran in %s, want the daemon's own %s", cwd, daemonCwd)
	}
}

// The bin-directory prepend that makes `cexec` resolve by name in a tool sidecar is the `cexecd`
// arm's alone: a build is not a caller's command, and it runs on the container's own PATH.
func TestBuildRunsOnTheContainersOwnPath(t *testing.T) {
	withBinDir(t)
	sock := newBuildDaemon(t, newFakeKaniko(t), nil)

	got := run(t, sock, Command{Argv: []string{"--no-push"}}, "")

	if path := reported(t, got.stdout, "path"); path != os.Getenv("PATH") {
		t.Errorf("the build ran with PATH %q, want the container's own %q", path, os.Getenv("PATH"))
	}
}

// KANIKO_DIR is the one variable that would move kaniko's directory out from under the sweep — and
// take /kaniko/executor with it, breaking every later build on this daemon — so a request carrying it
// is refused rather than layered over the daemon's own environment.
func TestBuildRefusesARequestThatMovesTheKanikoRoot(t *testing.T) {
	sock := newBuildDaemon(t, newFakeKaniko(t), nil)
	_, err := Start(sock, Command{
		Argv:   []string{"--no-push"},
		Env:    []string{"KANIKO_DIR=/kubecoderenvtools/var/elsewhere"},
		Stdin:  devNull(t),
		Stdout: devNull(t),
		Stderr: devNull(t),
	})
	assertFailure(t, err, FailSetup)
}

// --kaniko-dir is the same relocation in flag form, and strictly stronger: it takes precedence over
// the variable. The client passes every flag it does not own through byte-identical, so a refusal
// that lived only there would be goodwill; this one is the daemon's own, in both pflag spellings.
func TestBuildRefusesTheFlagThatMovesTheKanikoRoot(t *testing.T) {
	sock := newBuildDaemon(t, newFakeKaniko(t), nil)
	for _, args := range [][]string{
		{"--no-push", "--kaniko-dir", "/kubecoderenvtools/var/elsewhere"},
		{"--no-push", "--kaniko-dir=/kubecoderenvtools/var/elsewhere"},
	} {
		_, err := Start(sock, Command{
			Argv:   args,
			Stdin:  devNull(t),
			Stdout: devNull(t),
			Stderr: devNull(t),
		})
		assertFailure(t, err, FailSetup)
	}
}

// kaniko unpacks the stdin tar into one fixed directory, so two executors at once would build each
// other's context. The gate holds for the whole build, not just its setup.
func TestBuildRunsOneBuildAtATime(t *testing.T) {
	root := newFakeKaniko(t)
	sock := newBuildDaemon(t, root, nil)

	var wg sync.WaitGroup
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			buildQuietly(t, sock)
		}()
	}
	wg.Wait()

	if got := readTrace(t, root); got != oneBuild+oneBuild {
		t.Errorf("the two builds interleaved: %q", got)
	}
}

// buildQuietly runs one build with /dev/null on all three streams. It reports through Errorf rather
// than Fatalf, so it is safe to call from a goroutine.
func buildQuietly(t *testing.T, sock string) {
	f, err := os.OpenFile(os.DevNull, os.O_RDWR, 0)
	if err != nil {
		t.Errorf("open %s: %v", os.DevNull, err)
		return
	}
	defer func() { _ = f.Close() }()

	sess, err := Start(sock, Command{
		Argv:   []string{"--no-push"},
		Env:    []string{"EXECUTOR_SLEEP=0.2"},
		Stdin:  f,
		Stdout: f,
		Stderr: f,
	})
	if err != nil {
		t.Errorf("Start: %v", err)
		return
	}
	if _, err := sess.Wait(); err != nil {
		t.Errorf("Wait: %v", err)
	}
	if err := sess.Close(); err != nil {
		t.Errorf("Close: %v", err)
	}
}

// A build reads its context off the stdin descriptor, so a request that asks for a terminal has
// nowhere for the context to come from and is refused as itself.
func TestBuildRefusesATerminalRequest(t *testing.T) {
	sock := newBuildDaemon(t, newFakeKaniko(t), nil)
	_, err := Start(sock, Command{Argv: []string{"--no-push"}, TTY: true, Rows: 24, Cols: 80})
	assertFailure(t, err, FailSetup)
}

// The two flags the daemon owns are pinned at the production paths, and the dockerfile rewrite is
// unconditional in every form pflag accepts — including the form where the client named none at all,
// which is the case that would otherwise resolve kaniko's bare "Dockerfile" default against whatever
// is lying around in the process cwd.
func TestBuildArgvRewritesContextAndDockerfile(t *testing.T) {
	cases := []struct {
		name string
		args []string
		want string
	}{
		{"no dockerfile flag", []string{"--no-push"}, "/kaniko/buildcontext/Dockerfile"},
		{"long form", []string{"--dockerfile", "sub/Dockerfile"}, "/kaniko/buildcontext/sub/Dockerfile"},
		{"long form joined", []string{"--dockerfile=sub/Dockerfile"}, "/kaniko/buildcontext/sub/Dockerfile"},
		{"shorthand", []string{"-f", "sub/Dockerfile"}, "/kaniko/buildcontext/sub/Dockerfile"},
		{"shorthand attached", []string{"-fsub/Dockerfile"}, "/kaniko/buildcontext/sub/Dockerfile"},
		{"shorthand joined", []string{"-f=sub/Dockerfile"}, "/kaniko/buildcontext/sub/Dockerfile"},
		{"last occurrence wins", []string{"-f", "a/Dockerfile", "--dockerfile=b/Dockerfile"}, "/kaniko/buildcontext/b/Dockerfile"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			argv, fail := buildArgv(kanikoRoot, []string{"--cleanup"}, c.args)
			if fail != nil {
				t.Fatalf("buildArgv(%v) failed: %s", c.args, fail.Message)
			}
			want := append([]string{"/kaniko/executor", "--cleanup"}, c.args...)
			want = append(want, "--context=tar://stdin", "--dockerfile="+c.want)
			if !slices.Equal(argv, want) {
				t.Errorf("buildArgv(%v) =\n  %v\nwant\n  %v", c.args, argv, want)
			}
		})
	}
}

// A dockerfile outside the streamed context is refused as the daemon's own failure, naming the value:
// kaniko's error for an unresolvable dockerfile is a fixed string carrying no path at all.
func TestBuildArgvRefusesADockerfileOutsideTheContext(t *testing.T) {
	for _, rel := range []string{"/etc/passwd", "../outside/Dockerfile", "sub/../../outside"} {
		argv, fail := buildArgv(kanikoRoot, nil, []string{"--dockerfile", rel})
		if fail == nil {
			t.Errorf("buildArgv(--dockerfile %s) = %v, want a refusal", rel, argv)
			continue
		}
		if fail.Reason != FailSetup || !strings.Contains(fail.Message, rel) {
			t.Errorf("buildArgv(--dockerfile %s) failed %q/%q, want a setup failure naming the value",
				rel, fail.Reason, fail.Message)
		}
	}
}

// The snapshot is taken at startup and a root that is not there is a startup failure, not a daemon
// that sweeps nothing.
func TestNewBuilderNeedsItsRoot(t *testing.T) {
	if _, err := NewBuilder(filepath.Join(t.TempDir(), "not-there"), nil); err == nil {
		t.Error("NewBuilder over a missing root = nil, want a startup error")
	}
}

// The socket path is required; everything after it is an executor flag.
func TestRunBuildDaemonRequiresASocketPath(t *testing.T) {
	if err := RunBuildDaemon(nil); err == nil {
		t.Error("RunBuildDaemon(nil) = nil, want a usage error")
	}
}

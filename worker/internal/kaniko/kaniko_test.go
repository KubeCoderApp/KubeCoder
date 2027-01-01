package kaniko

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/execsock"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/manual"
)

// The client is exercised END TO END against a REAL builder daemon over a REAL socket, with a real
// child process standing in for /kaniko/executor and a real directory standing in for /kaniko. That
// is what makes the properties this phase owns provable with no cluster: the context that arrives is
// read back out of the stream the stand-in executor captured, and every failure shape is produced by
// the transport rather than by a fake.

// standInExecutor reports the argv it was handed, captures the whole stdin stream to a file OUTSIDE
// the swept kaniko root, and exits with the code baked into it.
func standInExecutor(exitCode int) string {
	return fmt.Sprintf(`#!/bin/sh
root=$(dirname "$0")
echo "argv $*"
cat > "$root/../context.tar.gz"
exit %d
`, exitCode)
}

// slowExecutor holds the daemon's single build slot for d, so a second client has a queue to wait in.
// It marks the slot taken before sleeping, so a test can wait for the queue to be occupied instead of
// racing it.
func slowExecutor(d time.Duration) string {
	return fmt.Sprintf(`#!/bin/sh
root=$(dirname "$0")
: > "$root/../running"
sleep %.1f
cat > /dev/null
`, d.Seconds())
}

// deadExecutor exits before reading a byte of stdin: the shape that widows the client's pipe and, but
// for the client closing its own copy of the read end, would park the packer forever on a full buffer.
const deadExecutor = `#!/bin/sh
exit 3
`

// newBuilder starts a builder-mode daemon over a stand-in kaniko root carrying script as its
// executor, and returns the socket path plus the root's parent (where the executor drops what it
// captured, out of reach of the pre-exec sweep).
func newBuilder(t *testing.T, script string) (socket, spool string) {
	t.Helper()
	spool = t.TempDir()
	root := filepath.Join(spool, "kaniko")
	if err := os.MkdirAll(root, 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", root, err)
	}
	if err := os.WriteFile(filepath.Join(root, "executor"), []byte(script), 0o755); err != nil {
		t.Fatalf("write the stand-in executor: %v", err)
	}
	builder, err := execsock.NewBuilder(root, nil)
	if err != nil {
		t.Fatalf("NewBuilder: %v", err)
	}
	socket = filepath.Join(t.TempDir(), "exec.sock")
	srv, err := execsock.Listen(socket, execsock.WithBuilder(builder))
	if err != nil {
		t.Fatalf("Listen: %v", err)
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
	return socket, spool
}

// outcome is one client run: its exit code, what the client itself said, and what the build wrote to
// the caller's own descriptors.
type outcome struct {
	code int
	// client is what the client wrote to Err — the transfer report and every diagnostic — and out what
	// it wrote to Out, which is only ever help. They are collected SEPARATELY because that split is
	// the whole of "a caller redirecting stdout gets only what the executor wrote".
	client string
	out    string
	stdout string
	stderr string
}

// streams are the real descriptors one client run hands the build — real files, the way they are in a
// dev container — plus the drains collecting what the build wrote through them. They are built on the
// TEST's own goroutine so `run` itself needs no *testing.T and is safe to call from a background one.
type streams struct {
	stdout, stderr *os.File
	collect        func() (string, string)
}

func newStreams(t *testing.T) streams {
	t.Helper()
	outR, outW, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}
	errR, errW, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}
	var wg sync.WaitGroup
	var out, errOut []byte
	wg.Add(2)
	go func() { defer wg.Done(); out, _ = io.ReadAll(outR) }()
	go func() { defer wg.Done(); errOut, _ = io.ReadAll(errR) }()
	return streams{stdout: outW, stderr: errW, collect: func() (string, string) {
		_ = outW.Close()
		_ = errW.Close()
		wg.Wait()
		_ = outR.Close()
		_ = errR.Close()
		return string(out), string(errOut)
	}}
}

// run drives one client invocation over s and returns everything it produced.
func (s streams) run(socket, pwd string, argv ...string) outcome {
	var client, out bytes.Buffer
	code := Run(Deps{
		Out:    &out,
		Err:    &client,
		Stdout: s.stdout,
		Stderr: s.stderr,
		Socket: socket,
		Pwd:    pwd,
	}, argv)
	stdout, stderr := s.collect()
	return outcome{code: code, client: client.String(), out: out.String(), stdout: stdout, stderr: stderr}
}

// runClient is the whole of the above for a test that runs one client on its own goroutine.
func runClient(t *testing.T, socket, pwd string, argv ...string) outcome {
	t.Helper()
	return newStreams(t).run(socket, pwd, argv...)
}

// fixture writes a build context: a Dockerfile plus whatever else the case needs.
func fixture(t *testing.T, files map[string]string) string {
	t.Helper()
	dir := t.TempDir()
	for name, body := range files {
		path := filepath.Join(dir, name)
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatalf("mkdir for %s: %v", name, err)
		}
		if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
			t.Fatalf("write %s: %v", name, err)
		}
	}
	return dir
}

// incompressible returns n bytes gzip cannot shrink, from a fixed seed so a failure is reproducible.
func incompressible(n int) string {
	b := make([]byte, n)
	state := uint64(0x9e3779b97f4a7c15)
	for i := range b {
		state = state*6364136223846793005 + 1442695040888963407
		b[i] = byte(state >> 33)
	}
	return string(b)
}

// arrived reads back the gzipped tar the stand-in executor captured and returns its entry names
// mapped to their bodies. Reading through gzip.NewReader is kaniko's own constructor, so every use of
// this doubles as the proof that the stream is gzipped (R5).
func arrived(t *testing.T, spool string) map[string]string {
	t.Helper()
	f, err := os.Open(filepath.Join(spool, "context.tar.gz"))
	if err != nil {
		t.Fatalf("the executor captured no context: %v", err)
	}
	defer f.Close()
	gz, err := gzip.NewReader(f)
	if err != nil {
		t.Fatalf("the captured context is not gzipped: %v", err)
	}
	entries := map[string]string{}
	tr := tar.NewReader(gz)
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatalf("read the captured context: %v", err)
		}
		body, err := io.ReadAll(tr)
		if err != nil {
			t.Fatalf("read %s out of the captured context: %v", hdr.Name, err)
		}
		entries[hdr.Name] = string(body)
	}
	return entries
}

// argvSeen returns the argv the stand-in executor reported.
func argvSeen(t *testing.T, out string) []string {
	t.Helper()
	for _, line := range strings.Split(out, "\n") {
		if rest, ok := strings.CutPrefix(line, "argv "); ok {
			return strings.Fields(rest)
		}
	}
	t.Fatalf("the executor reported no argv:\n%s", out)
	return nil
}

// TestBuildStreamsTheContextAndPropagatesTheExitCode is the whole flow: the context tarred here
// arrives in the builder, and the build's exit code is the client's.
func TestBuildStreamsTheContextAndPropagatesTheExitCode(t *testing.T) {
	socket, spool := newBuilder(t, standInExecutor(7))
	ctx := fixture(t, map[string]string{
		"Dockerfile":    "FROM scratch\nCOPY . /\n",
		"app/main.go":   "package main\n",
		"README.md":     "hello\n",
		".dockerignore": "README.md\n",
	})

	got := runClient(t, socket, ctx, "--no-push", "--destination", "registry:5000/thing")
	if got.code != 7 {
		t.Fatalf("exit code = %d, want the executor's 7 (client said %q)", got.code, got.client)
	}

	entries := arrived(t, spool)
	if entries["Dockerfile"] != "FROM scratch\nCOPY . /\n" {
		t.Errorf("the Dockerfile did not arrive intact: %q", entries["Dockerfile"])
	}
	if entries["app/main.go"] != "package main\n" {
		t.Errorf("a nested file did not arrive: %q", entries["app/main.go"])
	}
	if _, ok := entries["README.md"]; ok {
		t.Errorf("an ignored file crossed the wire anyway")
	}
	// The ignore file itself is always in the tar, whatever it says about anything else.
	if _, ok := entries[".dockerignore"]; !ok {
		t.Errorf("the ignore file did not arrive; entries: %v", sortedKeys(entries))
	}
}

func sortedKeys(m map[string]string) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// TestBuildArgvIsTheExecutorsArgumentsAlone pins what crosses: every pass-through argument
// byte-identical and in order, the dockerfile normalised to context-relative, and NO --context of the
// client's own — the only context is the stream, and the daemon appends that itself.
func TestBuildArgvIsTheExecutorsArgumentsAlone(t *testing.T) {
	socket, spool := newBuilder(t, standInExecutor(0))
	ctx := fixture(t, map[string]string{"build/Dockerfile": "FROM scratch\n"})
	here := fixture(t, nil)

	got := runClient(t, socket, here,
		"--no-push", "--context", ctx, "--dockerfile", filepath.Join(ctx, "build", "Dockerfile"),
		"--build-arg", "V=1", "--destination", "registry:5000/thing")
	if got.code != 0 {
		t.Fatalf("exit code = %d, want 0 (client said %q)", got.code, got.client)
	}

	argv := argvSeen(t, got.stdout)
	want := []string{
		"--no-push", "--build-arg", "V=1", "--destination", "registry:5000/thing",
		"--dockerfile=build/Dockerfile",
		"--context=tar://stdin", "--dockerfile=" + filepath.Join(spool, "kaniko", "buildcontext", "build/Dockerfile"),
	}
	// The last two are the daemon's; everything before them is the client's, in its own order.
	if len(argv) < len(want) {
		t.Fatalf("executor argv = %v, want it to end with %v", argv, want)
	}
	got2 := argv[len(argv)-len(want):]
	for i := range want {
		if got2[i] != want[i] {
			t.Fatalf("executor argv = %v, want the tail %v", argv, want)
		}
	}
	for _, arg := range argv {
		if arg == "--context" || (strings.HasPrefix(arg, "--context=") && arg != "--context=tar://stdin") {
			t.Errorf("the client passed a --context of its own through: %v", argv)
		}
	}
}

// TestBuildReadsTheShorthandFlags covers the pflag forms the executor itself accepts. A form the
// client missed would tar a different directory than the one the build reads, so this is correctness
// rather than convenience.
func TestBuildReadsTheShorthandFlags(t *testing.T) {
	ctx := fixture(t, map[string]string{"sub/Containerfile": "FROM scratch\n", "sub/x": "x\n"})
	here := fixture(t, nil)

	for _, args := range [][]string{
		{"-c", ctx, "-f", "sub/Containerfile"},
		{"-c" + ctx, "-fsub/Containerfile"},
		{"-c=" + ctx, "-f=sub/Containerfile"},
		{"--context=" + ctx, "--dockerfile=sub/Containerfile"},
	} {
		socket, spool := newBuilder(t, standInExecutor(0))
		got := runClient(t, socket, here, args...)
		if got.code != 0 {
			t.Fatalf("%v: exit code = %d, want 0 (client said %q)", args, got.code, got.client)
		}
		if entries := arrived(t, spool); entries["sub/x"] != "x\n" {
			t.Errorf("%v: the context did not arrive; entries: %v", args, sortedKeys(entries))
		}
		if argv := argvSeen(t, got.stdout); !contains(argv, "--dockerfile=sub/Containerfile") {
			t.Errorf("%v: the normalised dockerfile did not cross: %v", args, argv)
		}
	}
}

func contains(haystack []string, needle string) bool {
	for _, s := range haystack {
		if s == needle {
			return true
		}
	}
	return false
}

// TestOutputFileFlagsAreRefused: they write in the builder, which this container cannot read and the
// pre-exec sweep empties. Refused with a message naming the flag, before anything is dialled. The
// table is the executor's whole output-file family, --tarPath included: it is the still-accepted
// deprecated alias of --tar-path, so a refusal that missed it would be bypassable by spelling.
func TestOutputFileFlagsAreRefused(t *testing.T) {
	socket, spool := newBuilder(t, standInExecutor(0))
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})

	for _, arg := range []string{
		"--tar-path", "--tar-path=/tmp/x.tar", "--tarPath", "--tarPath=/tmp/x.tar",
		"--digest-file", "--image-name-with-digest-file=/tmp/d",
		"--image-name-tag-with-digest-file", "--oci-layout-path=/tmp/layout",
	} {
		got := runClient(t, socket, ctx, arg, "/tmp/out")
		if got.code != exitSetup {
			t.Errorf("%s: exit code = %d, want %d", arg, got.code, exitSetup)
		}
		name := strings.SplitN(arg, "=", 2)[0]
		if !strings.Contains(got.client, name) {
			t.Errorf("%s: the refusal does not name the flag: %q", arg, got.client)
		}
	}
	if _, err := os.Stat(filepath.Join(spool, "context.tar.gz")); err == nil {
		t.Errorf("a refused invocation reached the builder anyway")
	}
}

// TestABuildTheDaemonRefusesIsReportedAsSuch: --kaniko-dir moves kaniko's directory out from under the
// daemon's sweep, so the daemon refuses it — the client passes flags through byte-identical, which is
// exactly why that refusal is the daemon's to make. What the client owes is carrying the builder's own
// reason back, at the setup exit code, without a byte of context crossing.
func TestABuildTheDaemonRefusesIsReportedAsSuch(t *testing.T) {
	socket, spool := newBuilder(t, standInExecutor(0))
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})

	got := runClient(t, socket, ctx, "--no-push", "--kaniko-dir", "/tmp/relocated")
	if got.code != exitSetup {
		t.Fatalf("exit code = %d, want %d (client said %q)", got.code, exitSetup, got.client)
	}
	if !strings.Contains(got.client, "refused the build") || !strings.Contains(got.client, "--kaniko-dir") {
		t.Errorf("the message does not carry the builder's own reason: %q", got.client)
	}
	if _, err := os.Stat(filepath.Join(spool, "context.tar.gz")); err == nil {
		t.Errorf("a refused build streamed its context anyway")
	}
}

// TestAnExecutorThatCannotSpawnIsNotARefusal: the daemon took the request and failed to start the
// executor. That is a different exit code because it is a different thing to fix — no change to the
// invocation would help — and it is the shape a bricked builder reports through.
func TestAnExecutorThatCannotSpawnIsNotARefusal(t *testing.T) {
	socket, spool := newBuilder(t, standInExecutor(0))
	// Still there, so the boot snapshot keeps it and the sweep is not what fails; just not executable.
	if err := os.Chmod(filepath.Join(spool, "kaniko", "executor"), 0o644); err != nil {
		t.Fatalf("chmod the stand-in executor: %v", err)
	}
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})

	got := runClient(t, socket, ctx, "--no-push")
	if got.code != exitStart {
		t.Fatalf("exit code = %d, want %d (client said %q)", got.code, exitStart, got.client)
	}
	if !strings.Contains(got.client, "could not start the executor") {
		t.Errorf("the message does not say the executor never started: %q", got.client)
	}
}

// TestWithoutABuilderSaysHowToGetOneWithoutBlamingTheManifest is failure shape (a): the discovery
// variable's ABSENCE is the signal, and it names no cause — SocketEnv is projected at compose time,
// so it is equally absent when the manifest never asked for a builder and when a running pod
// predates the manifest edit that did. The message stays actionable without instructing a dev to add
// a key that may already be set and without attributing the absence to the deployment.
func TestWithoutABuilderSaysHowToGetOneWithoutBlamingTheManifest(t *testing.T) {
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})
	got := runClient(t, "", ctx, "--no-push")
	if got.code != exitSetup {
		t.Fatalf("exit code = %d, want %d", got.code, exitSetup)
	}
	for _, want := range []string{"no image builder", "imageBuilder: true", ".kubecoder/config.yaml", "kc env restart"} {
		if !strings.Contains(got.client, want) {
			t.Errorf("the not-enabled message is missing %q: %q", want, got.client)
		}
	}
	if strings.Contains(got.client, "add `imageBuilder: true`") {
		t.Errorf("the message tells the dev to add a key that may already be set: %q", got.client)
	}
	if strings.Contains(got.client, "deployment") {
		t.Errorf("the message blames the deployment, which the client has no signal for: %q", got.client)
	}
	if got.out != "" {
		t.Errorf("a diagnostic landed on the client's stdout: %q", got.out)
	}
}

// TestARestartingBuilderSaysSo is failure shape (b), in both its forms: the stale socket file the
// emptyDir keeps across a restart (a dial gets ECONNREFUSED) and a builder that has never bound (no
// such file). Neither may surface as a raw dial error.
func TestARestartingBuilderSaysSo(t *testing.T) {
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})
	stale := filepath.Join(t.TempDir(), "exec.sock")
	if err := os.WriteFile(stale, nil, 0o666); err != nil {
		t.Fatalf("write the stale socket file: %v", err)
	}

	for _, socket := range []string{stale, filepath.Join(t.TempDir(), "never-bound.sock")} {
		got := runClient(t, socket, ctx, "--no-push")
		if got.code != exitSetup {
			t.Errorf("%s: exit code = %d, want %d", socket, got.code, exitSetup)
		}
		if !strings.Contains(got.client, "starting or restarting") {
			t.Errorf("%s: the message does not say the builder is coming back: %q", socket, got.client)
		}
	}
}

// TestQueueTimeoutTellsTheAgentHowToWaitLonger is failure shape (c) and ruling 3: the message is the
// entire mechanism by which an agent recovers, so it states that another build is in progress and
// that the wait extends with --timeout.
func TestQueueTimeoutTellsTheAgentHowToWaitLonger(t *testing.T) {
	socket, spool := newBuilder(t, slowExecutor(3*time.Second))
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})

	release := holdTheSlot(t, socket, spool, ctx)
	defer release()

	got := runClient(t, socket, ctx, "--no-push", "--timeout", "1")
	if got.code != exitSetup {
		t.Fatalf("exit code = %d, want %d (client said %q)", got.code, exitSetup, got.client)
	}
	for _, want := range []string{"another build is in progress", "--timeout"} {
		if !strings.Contains(got.client, want) {
			t.Errorf("the queue-timeout message is missing %q: %q", want, got.client)
		}
	}
	// Nothing was tarred: a build that never got a slot does no context work, so the timeout arrives
	// before any transfer noise.
	if strings.Contains(got.client, "Sending context") {
		t.Errorf("the client tarred before it had a slot: %q", got.client)
	}
}

// holdTheSlot starts a build that occupies the daemon's single slot and returns a release that waits
// for it. It blocks until the slot is provably taken, so the test that follows queues rather than
// racing. Its own output goes nowhere — only the test's second build is under inspection.
func holdTheSlot(t *testing.T, socket, spool, ctx string) func() {
	t.Helper()
	null, err := os.OpenFile(os.DevNull, os.O_RDWR, 0)
	if err != nil {
		t.Fatalf("open %s: %v", os.DevNull, err)
	}
	t.Cleanup(func() { _ = null.Close() })
	done := make(chan struct{})
	go func() {
		defer close(done)
		Run(Deps{Out: io.Discard, Err: io.Discard, Stdout: null, Stderr: null, Socket: socket, Pwd: ctx}, []string{"--no-push"})
	}()
	marker := filepath.Join(spool, "running")
	for i := 0; i < 200; i++ {
		if _, err := os.Stat(marker); err == nil {
			return func() { <-done }
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("the first build never took the slot")
	return nil
}

// sentLine matches the transfer report's closing line.
var sentLine = regexp.MustCompile(`Sent [0-9.]+ [A-Za-z]+ of context in ([0-9.]+)s`)

// TestTheTransferReportBracketsTheStream is R10: one line opening the transfer, one closing it with
// the uncompressed byte count and the elapsed time.
func TestTheTransferReportBracketsTheStream(t *testing.T) {
	socket, _ := newBuilder(t, standInExecutor(0))
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n", "payload": strings.Repeat("x", 40_000)})

	got := runClient(t, socket, ctx, "--no-push")
	if got.code != 0 {
		t.Fatalf("exit code = %d, want 0 (client said %q)", got.code, got.client)
	}
	if !strings.Contains(got.client, "Sending context...") {
		t.Errorf("no opening line: %q", got.client)
	}
	m := sentLine.FindStringSubmatch(got.client)
	if m == nil {
		t.Fatalf("no closing line: %q", got.client)
	}
	// The headline is the UNCOMPRESSED size — the quantity a better .dockerignore shrinks. The payload
	// alone is 40 kB of one byte, which gzip crushes, so a compressed headline would read in bytes.
	if !strings.Contains(got.client, "KiB of context") {
		t.Errorf("the headline is not the uncompressed size: %q", got.client)
	}
	// Both lines go to the client's own STDERR: never to the descriptors the build writes through, and
	// never to the client's stdout — `kaniko … > image.log` has to hold what the executor wrote and
	// nothing else.
	if strings.Contains(got.stdout, "Sending context") || strings.Contains(got.stderr, "Sending context") {
		t.Errorf("the transfer report leaked into the build's streams")
	}
	if got.out != "" {
		t.Errorf("the client wrote to its own stdout: %q", got.out)
	}
}

// TestTheClockStartsWhenStreamingStarts is R10's third consequence: a build that waited in the queue
// must not report that wait as its send time.
func TestTheClockStartsWhenStreamingStarts(t *testing.T) {
	socket, spool := newBuilder(t, slowExecutor(time.Second))
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})

	release := holdTheSlot(t, socket, spool, ctx)
	defer release()

	began := time.Now()
	got := runClient(t, socket, ctx, "--no-push")
	waited := time.Since(began)
	if got.code != 0 {
		t.Fatalf("exit code = %d, want 0 (client said %q)", got.code, got.client)
	}
	if waited < 500*time.Millisecond {
		t.Fatalf("the second build did not queue behind the first (%s); the test proves nothing", waited)
	}
	m := sentLine.FindStringSubmatch(got.client)
	if m == nil {
		t.Fatalf("no closing line: %q", got.client)
	}
	reported, err := strconv.ParseFloat(m[1], 64)
	if err != nil {
		t.Fatalf("unreadable duration %q: %v", m[1], err)
	}
	if reported > 0.4 {
		t.Errorf("reported send took %ss after a %s queue wait; the clock started too early", m[1], waited)
	}
}

// TestABuildThatDiesEarlyReportsItsStatus is R18 in one shape: the executor exits without reading a
// byte, so the packer's pipe widows. That only happens because the client closed its own copy of the
// read end — with it retained the packer would block forever on a full buffer — and EPIPE there means
// "report the build's status", not an error of the client's.
func TestABuildThatDiesEarlyReportsItsStatus(t *testing.T) {
	socket, _ := newBuilder(t, deadExecutor)
	// INCOMPRESSIBLE, and far past a pipe's 64 KB buffer: what has to fill that buffer is the
	// COMPRESSED stream, so a repetitive payload of any size would cross in one go and prove nothing.
	ctx := fixture(t, map[string]string{
		"Dockerfile": "FROM scratch\n",
		"big":        incompressible(1 << 20),
	})

	s := newStreams(t)
	done := make(chan outcome, 1)
	go func() { done <- s.run(socket, ctx, "--no-push") }()
	select {
	case got := <-done:
		if got.code != 3 {
			t.Fatalf("exit code = %d, want the executor's 3 (client said %q)", got.code, got.client)
		}
		if sentLine.MatchString(got.client) {
			t.Errorf("the client claimed a completed send after the build died: %q", got.client)
		}
	case <-time.After(20 * time.Second):
		t.Fatalf("the client hung on a build that died before reading its context")
	}
}

// TestTheDockerfileMustExistBeforeAnythingIsDialled: the existence check is the client's (the daemon
// cannot stat a context the executor has not unpacked yet), it names the dev-container path, and it
// happens before the queue wait and before any transfer.
func TestTheDockerfileMustExistBeforeAnythingIsDialled(t *testing.T) {
	socket, spool := newBuilder(t, standInExecutor(0))
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})

	got := runClient(t, socket, ctx, "--no-push", "--dockerfile", "Dockerfile.missing")
	if got.code != exitSetup {
		t.Fatalf("exit code = %d, want %d", got.code, exitSetup)
	}
	if !strings.Contains(got.client, filepath.Join(ctx, "Dockerfile.missing")) {
		t.Errorf("the message does not name the dev-container path: %q", got.client)
	}
	if _, err := os.Stat(filepath.Join(spool, "context.tar.gz")); err == nil {
		t.Errorf("the client dialled the builder before checking its own arguments")
	}
}

// TestADockerfileOutsideTheContextIsRefused: the builder sees nothing but the stream, so a dockerfile
// that is not in the tar cannot be read there whatever kaniko's own dir:// behaviour allowed.
func TestADockerfileOutsideTheContextIsRefused(t *testing.T) {
	socket, _ := newBuilder(t, standInExecutor(0))
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})
	outside := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})

	got := runClient(t, socket, ctx, "--no-push", "--dockerfile", filepath.Join(outside, "Dockerfile"))
	if got.code != exitSetup {
		t.Fatalf("exit code = %d, want %d (client said %q)", got.code, exitSetup, got.client)
	}
	if !strings.Contains(got.client, ctx) {
		t.Errorf("the message does not name the build context: %q", got.client)
	}
}

// TestARelativeDockerfileResolvesAgainstTheCwdFirst mirrors kaniko's own order — the literal path
// against the process cwd, then against the context root — while the tree is still here to resolve it
// against.
func TestARelativeDockerfileResolvesAgainstTheCwdFirst(t *testing.T) {
	socket, _ := newBuilder(t, standInExecutor(0))
	ctx := fixture(t, map[string]string{"here/Dockerfile.a": "FROM scratch\n", "elsewhere/Dockerfile.b": "FROM scratch\n"})
	here := filepath.Join(ctx, "here")

	// Resolved against the cwd, which is a subdirectory of the context.
	got := runClient(t, socket, here, "--no-push", "--context", ctx, "--dockerfile", "Dockerfile.a")
	if got.code != 0 {
		t.Fatalf("cwd-relative: exit code = %d, want 0 (client said %q)", got.code, got.client)
	}
	if argv := argvSeen(t, got.stdout); !contains(argv, "--dockerfile=here/Dockerfile.a") {
		t.Errorf("cwd-relative: dockerfile did not normalise: %v", argv)
	}

	// Not present under the cwd, so it falls through to the context root — kaniko's own fallback.
	socket2, _ := newBuilder(t, standInExecutor(0))
	got = runClient(t, socket2, here, "--no-push", "--context", ctx, "--dockerfile", "elsewhere/Dockerfile.b")
	if got.code != 0 {
		t.Fatalf("context-relative: exit code = %d, want 0 (client said %q)", got.code, got.client)
	}
	if argv := argvSeen(t, got.stdout); !contains(argv, "--dockerfile=elsewhere/Dockerfile.b") {
		t.Errorf("context-relative: dockerfile did not normalise: %v", argv)
	}
}

// TestAnUnreadablePathFailsNamingItself is R34: the tar runs as the dev-container user where the root
// builder used to read the tree for itself, so a path this user cannot read must say which one.
func TestAnUnreadablePathFailsNamingItself(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root reads a mode-0000 file, so there is no read boundary to prove")
	}
	socket, _ := newBuilder(t, standInExecutor(0))
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n", "secret": "x\n"})
	if err := os.Chmod(filepath.Join(ctx, "secret"), 0o000); err != nil {
		t.Fatalf("chmod: %v", err)
	}

	got := runClient(t, socket, ctx, "--no-push")
	if got.code != exitSetup {
		t.Fatalf("exit code = %d, want %d (client said %q)", got.code, exitSetup, got.client)
	}
	if !strings.Contains(got.client, filepath.Join(ctx, "secret")) {
		t.Errorf("the failure does not name the unreadable path: %q", got.client)
	}
	if sentLine.MatchString(got.client) {
		t.Errorf("the client claimed a completed send after a failed one: %q", got.client)
	}
}

// TestBadTimeoutIsAUsageError keeps the client's own flag from silently becoming an executor argument.
func TestBadTimeoutIsAUsageError(t *testing.T) {
	ctx := fixture(t, map[string]string{"Dockerfile": "FROM scratch\n"})
	for _, value := range []string{"soon", "-5", ""} {
		got := runClient(t, "/nonexistent.sock", ctx, "--timeout="+value, "--no-push")
		if got.code != exitSetup {
			t.Errorf("--timeout=%q: exit code = %d, want %d", value, got.code, exitSetup)
		}
		if !strings.Contains(got.client, "--timeout") {
			t.Errorf("--timeout=%q: the message does not name the flag: %q", value, got.client)
		}
	}
}

// TestHelpIsTheClientsOwn: the executor's help would cost a queue slot and a whole streamed context to
// print, and it does not describe the flags this client owns or the ones it refuses. Help is the ONE
// thing the client puts on stdout — everything else it says goes to stderr.
func TestHelpIsTheClientsOwn(t *testing.T) {
	const manualURL = "https://manual.test/help/"
	t.Setenv(manual.EnvVar, manualURL)
	for _, arg := range []string{"-h", "--help"} {
		got := runClient(t, "/nonexistent.sock", t.TempDir(), arg)
		if got.code != 0 {
			t.Errorf("%s: exit code = %d, want 0", arg, got.code)
		}
		for _, want := range []string{"--context", "--dockerfile", "--timeout", "--tar-path", "--tarPath", manualURL} {
			if !strings.Contains(got.out, want) {
				t.Errorf("%s: the help does not mention %q", arg, want)
			}
		}
		if got.client != "" {
			t.Errorf("%s: help wrote to the diagnostic stream: %q", arg, got.client)
		}
	}
}

// The manual pointer is the pod's (slice 201): a pod composed by a controller that stamps no manual
// URL gets the client's own help with no pointer at all rather than a line pointing nowhere.
func TestHelpOmitsTheManualPointerWithoutURL(t *testing.T) {
	t.Setenv(manual.EnvVar, "")
	if err := os.Unsetenv(manual.EnvVar); err != nil {
		t.Fatalf("unset %s: %v", manual.EnvVar, err)
	}
	got := runClient(t, "/nonexistent.sock", t.TempDir(), "--help")
	if got.code != 0 {
		t.Errorf("exit code = %d, want 0", got.code)
	}
	if got.out != Usage() {
		t.Errorf("help = %q, want Usage() and no footer", got.out)
	}
}

// TestHumanBytes pins the units the transfer report reads in.
func TestHumanBytes(t *testing.T) {
	for _, c := range []struct {
		n    int64
		want string
	}{{0, "0 B"}, {1023, "1023 B"}, {1024, "1.0 KiB"}, {26_214_400, "25.0 MiB"}, {1 << 30, "1.0 GiB"}} {
		if got := humanBytes(c.n); got != c.want {
			t.Errorf("humanBytes(%d) = %q, want %q", c.n, got, c.want)
		}
	}
}

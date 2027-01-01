package execsock

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

// kanikoRoot is kaniko's own directory in the builder container, and the only path in this file that
// is not derived from it. It is the executor's home AND its blanket self-exclusion: `/kaniko` is
// `defaultIgnoreList`'s first entry, so kaniko's own `--cleanup` never deletes anything under it —
// which is what the sweep below exists to do instead. Nothing of OURS lives here: `kanikod` runs off
// the worker ImageVolume and its socket is in the emptyDir, both under /kubecoderenvtools.
const kanikoRoot = "/kaniko"

const (
	// executorName and buildContextName are kaniko's, under kanikoRoot: the binary every request runs
	// and the directory the stdin tar unpacks into.
	executorName     = "executor"
	buildContextName = "buildcontext"
	// stdinContext is the only context this daemon ever builds from — kaniko reads it as a gzipped
	// tar off the descriptor the client passed as stdin.
	stdinContext = "tar://stdin"
	// defaultDockerfile is kaniko's own default for --dockerfile: a BARE name, resolved against the
	// process cwd, which is exactly why the rewrite below is unconditional.
	defaultDockerfile = "Dockerfile"
	// kanikoDirEnv and kanikoDirFlag are the two spellings of one relocation: checkKanikoDir copies
	// kanikoRoot to the named path and then removes kanikoRoot (cmd/executor/cmd/root.go:298-320), so a
	// build that asks for it leaves its residue outside the swept root and takes the executor with it —
	// every later build on this daemon then finds neither. The flag takes precedence over the variable,
	// and the client passes flags through byte-identical by design, so refusing one spelling and not
	// the other would leave the sweep's guarantee resting on client goodwill.
	kanikoDirEnv  = "KANIKO_DIR"
	kanikoDirFlag = "--kaniko-dir"
	// resetDirName is where the pre-build reset stages the throwaway build it runs, under kanikoRoot:
	// the sweep takes it out again, since the boot snapshot is the keep-set.
	resetDirName = "reset"
	// resetDockerfileBody is the smallest build kaniko accepts — a zero-byte Dockerfile is refused with
	// "no build stages" — and one that reaches no registry: `FROM scratch` has no base image to pull
	// and no step to run.
	resetDockerfileBody = "FROM scratch\n"
	// dirContext is kaniko's local-directory context scheme. The reset is the only build this daemon
	// runs that does not read its context off stdin, because the stdin it was handed belongs to the
	// build that follows.
	dirContext = "dir://"
	// resetWaitDelay is how long the reset's Wait holds on, once the executor has exited or been
	// killed, for a pipe a straggler still holds: past it the reset returns rather than hold the slot.
	resetWaitDelay = 5 * time.Second
	// tellGrace is how long a line to a client that has gone away is waited on: its stderr can still
	// have a reader, and can as well be a full pipe that nobody will ever empty.
	tellGrace = time.Second
)

// Builder is the `kanikod` mode of this transport: a serialize gate plus a request transform over the
// same server the tool sidecars run as `cexecd`. Three properties define it.
//
//   - **Every request runs the executor and nothing else.** The client's argv is not a command, it is
//     the executor's ARGUMENTS: the daemon prepends /kaniko/executor and the chart-supplied flag list
//     it carries on its own command line, and appends the two flags it owns. That is what turns the
//     0666 socket from an arbitrary root shell in a container into "run a build".
//   - **One build at a time.** kaniko is a one-build-per-process design that unpacks into a fixed
//     directory, so two concurrent executors would build each other's context. The gate is FIFO and
//     the wait is the client's to bound (R9); the daemon deliberately imposes no build timeout at all
//     — a client that goes away has its build killed by the existing disconnect path, which is the
//     only bound a build has.
//   - **A build leaves no process behind.** However it ended, what it started and did not end is
//     killed before its slot goes to the next build.
type Builder struct {
	root  string
	flags []string
	// keep is the boot snapshot: the entries kanikoRoot held when this daemon started. A container
	// restart always gives a fresh writable layer, so at boot that is exactly what the stock kaniko
	// image shipped — the keep-set cannot be got wrong by hand and cannot drift when the image
	// changes. Everything else is a previous build's residue.
	keep map[string]bool
	gate chan struct{}
	left leftovers
}

// NewBuilder takes the boot snapshot of root and returns the builder mode for a Server, carrying the
// executor flags the composer passed through from the chart (so a flag change is a chart change and
// never a worker release). root is a parameter, not the constant, so the whole sweep is exercised
// against a real directory in tests.
func NewBuilder(root string, executorFlags []string) (*Builder, error) {
	entries, err := os.ReadDir(root)
	if err != nil {
		return nil, fmt.Errorf("snapshot %s at startup: %w", root, err)
	}
	keep := make(map[string]bool, len(entries))
	for _, e := range entries {
		keep[e.Name()] = true
	}
	return &Builder{root: root, flags: executorFlags, keep: keep, gate: make(chan struct{}, 1)}, nil
}

// WithBuilder makes the server serve builds instead of commands.
func WithBuilder(b *Builder) Option { return func(s *Server) { s.builder = b } }

// acquire takes the single build slot, blocking until the build ahead of it has ended. A connection
// queued here holds its descriptors, which arrived close-on-exec and sit inert until they reach a
// child; a client that gives up meanwhile is caught by the disconnect watcher the moment it holds the
// slot, before its reset has started.
func (b *Builder) acquire() { b.gate <- struct{}{} }

// release hands the build slot to the next waiter.
func (b *Builder) release() { <-b.gate }

// prepare validates one request and rewrites it into the build it is allowed to be. It runs inside
// the build slot, because the reset and the sweep it performs would otherwise reclaim a running
// build's root and delete its context. ctx ends when the client goes away, and takes the reset with
// it.
func (b *Builder) prepare(ctx context.Context, req *Request) *failure {
	if req.TTY {
		return failf(FailSetup, "a build request passes stdin, stdout and stderr; it cannot ask for a terminal")
	}
	for _, kv := range req.Env {
		if name, _, ok := strings.Cut(kv, "="); ok && name == kanikoDirEnv {
			return failf(FailSetup, "a build request cannot set %s: it moves kaniko's directory out from under the sweep", kanikoDirEnv)
		}
	}
	for _, arg := range req.Argv {
		if arg == kanikoDirFlag || strings.HasPrefix(arg, kanikoDirFlag+"=") {
			return failf(FailSetup, "a build request cannot pass %s: it moves kaniko's directory out from under the sweep", kanikoDirFlag)
		}
	}
	argv, fail := buildArgv(b.root, b.flags, req.Argv)
	if fail != nil {
		return fail
	}
	if err := b.reset(ctx); err != nil && ctx.Err() == nil {
		// What a failed reset left behind is not knowable from here — an executor that exits non-zero
		// says nothing about how far --cleanup got — but a root with residue in it is a root most
		// builds still build on: the failure is the daemon's to report, not the build's to pay. A
		// reset killed because its client left is no failure: no build follows it.
		slog.Warn("resetting the container root failed; running the build anyway", "error", err)
	}
	if err := b.sweep(); err != nil {
		return failf(FailSetup, "%s", err)
	}
	req.Argv = argv
	// The build inherits the daemon's own working directory — the composer pins it to a mount that
	// survives kaniko's --cleanup — rather than taking one from the request. Nothing the executor
	// resolves is relative to it (the context is stdin and the dockerfile is absolute), and a cwd the
	// client could choose is a cwd a stale file could be shadowed from.
	req.Dir = ""
	return nil
}

// reset reclaims the container ROOT before a build, by running a throwaway `FROM scratch` build
// through kaniko's own `--cleanup`. That is the residue neither of the other two mechanisms reaches:
// the sweep below is scoped to kanikoRoot, and kaniko's own DeleteFilesystem is on its success path,
// so a build that failed part-way leaves the layers it had already extracted lying in `/` — which is
// how a `kube-coder-dev` build came to fail on `ln: /usr/local/bin/code: Already exists`. It runs
// before EVERY build, whatever the build ahead of it did, so there is no last-outcome state to get
// wrong; it runs BEFORE the sweep because it stages its own Dockerfile and context under kanikoRoot,
// which kaniko's blanket self-exclusion spares and the sweep then takes out.
//
// Three facts make pointing `--cleanup` at the root of a running daemon safe, and all three have to
// hold together:
//
//   - kaniko deletes no mount point: it ignore-lists every path it reads out of
//     /proc/self/mountinfo.
//   - Nothing of ours is outside a mount — the daemon binary comes from the /kubecoderenvtools
//     ImageVolume and its socket from the emptyDir mounted beside it.
//   - The daemon's own working directory is one of those mounts, pinned there by the composer, which
//     is also why prepare blanks req.Dir rather than honouring the client's. The reset inherits that
//     cwd for the same reason.
//
// The flags are the reset's own, not b.flags: `--cleanup` rides the chart's executor flags today, but
// an empty list is legal there, so borrowing it would rest this guarantee on chart configuration.
//
// The reset has no timer of its own, any more than the build does: ctx is the client's lifetime, and
// a client that gives up on its --timeout kills the reset's whole process group exactly as it would
// the build's, which is what hands the slot to the next build when a reset never returns.
func (b *Builder) reset(ctx context.Context) error {
	slog.Info("reclaiming the container root before this build")
	dir := filepath.Join(b.root, resetDirName)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return fmt.Errorf("stage the reset build: %w", err)
	}
	if err := os.WriteFile(filepath.Join(dir, defaultDockerfile), []byte(resetDockerfileBody), 0o644); err != nil {
		return fmt.Errorf("write the reset Dockerfile: %w", err)
	}
	argv := resetArgv(b.root)
	// What the reset has to say goes to the daemon's log, never to the client's streams.
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error {
		killGroup(cmd.Process.Pid)
		return nil
	}
	cmd.WaitDelay = resetWaitDelay
	var out bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &out
	if err := b.left.start(cmd); err != nil {
		return err
	}
	if err := cmd.Wait(); err != nil {
		return fmt.Errorf("%w: %s", err, strings.TrimSpace(out.String()))
	}
	return nil
}

// finish ends what a build left running and says so on the build's own stderr, which it closes. It
// runs once the executor has been waited for and before the client hears the build's status, so the
// line reaches a client that is still listening. ctx ends when the client goes away.
func (b *Builder) finish(ctx context.Context, stderr *os.File) {
	ended, err := b.left.end()
	var said strings.Builder
	if len(ended) > 0 {
		slog.Info("ended what the build left running", "count", len(ended), "processes", names(ended))
		noun := "processes"
		if len(ended) == 1 {
			noun = "process"
		}
		fmt.Fprintf(&said, "kanikod: ended %d %s this build left running: %s\n", len(ended), noun, names(ended))
	}
	if err != nil {
		slog.Warn("could not end everything the build left running", "error", err)
		fmt.Fprintf(&said, "kanikod: could not end everything this build left running: %s\n", err)
	}
	tell(ctx, stderr, said.String())
}

// tell writes text to a client's stderr and closes the daemon's copy of it. The write goes straight to
// whatever the client's stderr is, so it can block on a reader that does not read: like the build, it
// is bounded by the client's lifetime, and by tellGrace after that.
func tell(ctx context.Context, stderr *os.File, text string) {
	if text == "" {
		_ = stderr.Close()
		return
	}
	written := make(chan struct{})
	go func() {
		defer close(written)
		_, _ = io.WriteString(stderr, text)
		_ = stderr.Close()
	}()
	select {
	case <-written:
		return
	case <-ctx.Done():
	}
	select {
	case <-written:
	case <-time.After(tellGrace):
		slog.Warn("the build's client is gone and nobody reads its stderr; the line went to this log alone")
	}
}

// resetArgv is the reset's own executor invocation: the smallest build there is, read from a context
// on disk, pushed nowhere, and reclaiming the root on its way out.
func resetArgv(root string) []string {
	dir := filepath.Join(root, resetDirName)
	return []string{
		filepath.Join(root, executorName),
		"--cleanup",
		"--no-push",
		"--context=" + dirContext + dir,
		"--dockerfile=" + filepath.Join(dir, defaultDockerfile),
	}
}

// sweep deletes every entry under the builder's kaniko root that was not there at boot. It runs
// before EVERY exec, whether or not the build ahead of it reached its own exit path, because
// `--cleanup` cannot reach any of what it reclaims: the unpacked context (tar extraction is
// additive, so a file deleted from the repo between two builds would otherwise resurrect into the
// second image), the numeric per-stage scratch directories, and the Dockerfile /
// Dockerfile.dockerignore pair the executor copies in on every build — the second of which silently
// imposes the previous build's exclusions on the next build's `COPY .`.
func (b *Builder) sweep() error {
	entries, err := os.ReadDir(b.root)
	if err != nil {
		return fmt.Errorf("list %s: %w", b.root, err)
	}
	for _, e := range entries {
		if b.keep[e.Name()] {
			continue
		}
		path := filepath.Join(b.root, e.Name())
		slog.Info("sweeping what the last build left behind", "path", path)
		if err := os.RemoveAll(path); err != nil {
			return fmt.Errorf("sweep %s: %w", path, err)
		}
	}
	return nil
}

// buildArgv is the whole of "the daemon owns executor argv": the executor, then the chart-supplied
// flags, then the client's arguments, then the two flags the daemon owns.
//
// Those two come LAST because kaniko parses with pflag, where the last occurrence of a flag wins: a
// well-formed argv's own --context or --dockerfile is overridden without the daemon having to strip
// it out of an argv it does not otherwise interpret. An argv ending in a value-taking flag with no
// value is the shape that defeats that — pflag binds the appended flag as the missing value — and it
// is a build that fails on kaniko's own error either way.
//
//   - --context is always tar://stdin. There is no other context: the builder mounts no work dataset.
//   - --dockerfile is always an absolute path under the unpacked context, INCLUDING when the client
//     sent none — kaniko's own default is the bare "Dockerfile" resolved against the process cwd, and
//     kaniko itself writes a Dockerfile into /kaniko on every build, so the default is precisely the
//     case that would otherwise resolve against whatever is lying around.
func buildArgv(root string, flags, args []string) ([]string, *failure) {
	rel := dockerfileArg(args)
	if rel == "" {
		rel = defaultDockerfile
	}
	// The dockerfile is a path INSIDE the streamed context, so a value that is absolute or climbs out
	// of it is refused here rather than silently rewritten into a path kaniko cannot resolve — its
	// own error for that case ("please provide a valid path to a Dockerfile within the build context
	// with --dockerfile") carries no path at all.
	if !filepath.IsLocal(rel) {
		return nil, failf(FailSetup, "--dockerfile %q is not a path inside the build context", rel)
	}
	argv := make([]string, 0, len(flags)+len(args)+3)
	argv = append(argv, filepath.Join(root, executorName))
	argv = append(argv, flags...)
	argv = append(argv, args...)
	return append(argv,
		"--context="+stdinContext,
		"--dockerfile="+filepath.Join(root, buildContextName, rel),
	), nil
}

// dockerfileArg reads the dockerfile the client asked for out of arguments the daemon otherwise
// passes through byte-identical, in every form pflag accepts for kaniko's `--dockerfile` / `-f`. The
// last occurrence wins, which is the same rule the executor itself would apply. An empty result means
// the client named none.
func dockerfileArg(args []string) string {
	rel := ""
	for i := 0; i < len(args); i++ {
		switch arg := args[i]; {
		case arg == "--dockerfile", arg == "-f":
			if i+1 < len(args) {
				rel = args[i+1]
				i++
			}
		case strings.HasPrefix(arg, "--dockerfile="):
			rel = strings.TrimPrefix(arg, "--dockerfile=")
		case strings.HasPrefix(arg, "-f"):
			rel = strings.TrimPrefix(strings.TrimPrefix(arg, "-f"), "=")
		}
	}
	return rel
}

// RunBuildDaemon is the `kanikod` invocation name's arm: it binds the exec socket named by its first
// argument and serves builds on it until SIGTERM/SIGINT, taking every remaining argument as an
// executor flag to prepend to each build. Serving is what holds the builder container open, and the
// process is a child subreaper for as long as it does (leftovers).
func RunBuildDaemon(args []string) error {
	if len(args) == 0 {
		return fmt.Errorf("usage: kanikod <socket-path> [executor flag…]")
	}
	return serveBuilds(kanikoRoot, args[0], args[1:])
}

// serveBuilds is RunBuildDaemon over a given kaniko root.
func serveBuilds(root, socket string, executorFlags []string) error {
	builder, err := NewBuilder(root, executorFlags)
	if err != nil {
		return err
	}
	if err := builder.left.adopt(); err != nil {
		return err
	}
	srv, err := Listen(socket, WithBuilder(builder))
	if err != nil {
		return err
	}
	slog.Info("build daemon serving", "socket", socket, "executorFlags", strings.Join(executorFlags, " "))
	return serveUntilSignal(srv)
}

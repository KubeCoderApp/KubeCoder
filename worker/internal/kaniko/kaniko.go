// Package kaniko is the `kaniko` client: the dev-container half of the image builder, reached by the
// `kaniko` argv[0] basename the way `cexec` is reached by its own (D125). `kaniko --no-push --context
// …` builds an image in the builder sidecar and streams the build context to it.
//
// The builder mounts nothing of this container — no /work, no home, no kubeconfig — which is what
// makes a Dockerfile unable to reach the work dataset at all. What it builds from is therefore
// exactly what this client sends: the context is tarred HERE, where /work is at its true path, and
// crosses as a gzipped stream on the stdin descriptor the exec transport already passes. The daemon
// owns executor argv, so nothing here rewrites a path into builder space: the client interprets
// `--context` (to know which directory to tar), `--dockerfile` (normalised to context-relative) and
// its own `--timeout`, and passes every other argument through byte-identical.
//
// Three orderings in Run are load-bearing rather than incidental:
//
//   - **The queue slot is taken before any context work.** The builder runs one build at a time, so
//     the started reply is a QUEUE wait; tarring after it means a build that never got a slot did no
//     work and its timeout error arrives before any transfer noise.
//   - **The client's copy of the pipe's read end is closed the moment the build is running.** The
//     daemon holds the build's copy from then on; a retained duplicate here means the pipe never
//     widows when a build dies early, and the packer blocks forever on a full buffer instead of
//     getting EPIPE.
//   - **EPIPE is not an error of the client's.** It means the build ended before the context finished
//     crossing, so the build's own exit status is the answer and the transfer is not reported as a
//     completed send.
package kaniko

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/buildctx"
	"github.com/pvginkel/KubeCoder/worker/internal/execsock"
	"github.com/pvginkel/KubeCoder/worker/internal/manual"
)

// SocketEnv is the discovery variable the pod composer projects into the dev container: the
// image-builder socket's dev-container path. Its ABSENCE is the signal that this environment has no
// builder — nothing about whether one exists is ever inferred from a stat.
const SocketEnv = "KUBECODER_IMAGE_BUILDER_SOCKET"

// DefaultTimeout is how long the client waits for the builder's queue slot before giving up (ruling
// 3). Concurrent builds are very unlikely; the bound exists so an agent understands it must change
// tack rather than waiting indefinitely.
const DefaultTimeout = 120 * time.Second

// defaultDockerfile is kaniko's own default, resolved here against the context rather than against
// whatever the builder's working directory happens to hold.
const defaultDockerfile = "Dockerfile"

// Exit codes, the same taxonomy `cexec` uses:
//   - exitStart (1): the builder could not start the executor.
//   - exitTransport (125): the socket transport failed.
//   - exitSetup (255): the client's own setup/usage error, the not-enabled and restarting cases, a
//     refused flag, a context that could not be sent, and the queue timeout.
//   - otherwise the executor's own exit code, or 128+N when a signal killed it.
const (
	exitStart     = 1
	exitTransport = 125
	exitSetup     = 255
)

// refusedFlags write files in the builder's own filesystem, which this container cannot read and the
// daemon's pre-exec sweep deletes. Passing them through would silently produce nothing, so they are
// refused with a message that says why (R7). The capability regression is accepted.
//
// This is the executor's WHOLE output-file family, deprecated aliases included: --tarPath is
// --tar-path under another spelling, so refusing one and not the other would make the refusal a
// matter of how the caller typed it.
var refusedFlags = []string{
	"--tar-path", "--tarPath",
	"--digest-file",
	"--image-name-with-digest-file", "--image-name-tag-with-digest-file",
	"--oci-layout-path",
}

// Deps are the client's injectable seams. Everything that touches this process's environment lives
// here, so the whole flow runs against a real in-process builder daemon in tests.
type Deps struct {
	// Out is where a help request renders. Err is where every line the CLIENT itself writes goes —
	// the transfer report and every diagnostic — so a caller redirecting stdout gets only what the
	// executor wrote.
	Out io.Writer
	Err io.Writer

	// Stdout and Stderr are the caller's REAL descriptors, handed to the build over the socket. The
	// kernel moves the executor's bytes; nothing relays them, which is also why the transfer report's
	// position relative to the executor's output is not synchronised and must not be buffered into
	// looking as though it were.
	Stdout *os.File
	Stderr *os.File

	// Socket is the composer-projected builder socket path, empty when the environment has none.
	Socket string

	// Pwd is the dev container's working directory: the default build context, and the base a
	// relative --dockerfile resolves against first (kaniko's own order).
	Pwd string
}

// NewDeps wires the production seams.
func NewDeps() Deps {
	return Deps{
		Out:    os.Stdout,
		Err:    os.Stderr,
		Stdout: os.Stdout,
		Stderr: os.Stderr,
		Socket: os.Getenv(SocketEnv),
		Pwd:    pwd(),
	}
}

// pwd returns the process working directory, or empty when the kernel cannot name it.
func pwd() string {
	wd, err := os.Getwd()
	if err != nil {
		return ""
	}
	return wd
}

// Run is the client entrypoint: parse, resolve the context and the dockerfile, take the builder's
// queue slot, stream the context, and map the build's result to a process exit code. It never calls
// os.Exit — the code is returned up to main.
func Run(d Deps, argv []string) int {
	inv, err := parse(argv)
	if err != nil {
		if errors.Is(err, errHelp) {
			fmt.Fprint(d.Out, Usage(), manual.Footer)
			return 0
		}
		fmt.Fprintln(d.Err, "kaniko:", err)
		return exitSetup
	}

	// The socket's absence has two causes this client cannot tell apart — a manifest that never asked
	// for a builder, and one that asked on a deployment carrying no image-builder configuration —
	// because the composer projects SocketEnv only when both halves of the switch hold. The advice is
	// conditional so that it is true either way and never asks for a key that is already set.
	if d.Socket == "" {
		fmt.Fprintln(d.Err, "kaniko: this environment has no image builder; if .kubecoder/config.yaml does not set `imageBuilder: true`, add it and run `kc env restart` — if it already does, this KubeCoder deployment carries no image builder to give it, which `kc status` reports under issues")
		return exitSetup
	}

	p, err := resolve(d, inv)
	if err != nil {
		fmt.Fprintln(d.Err, "kaniko:", err)
		return exitSetup
	}
	return build(d, p)
}

// invocation is the parsed command line: the three flags the client owns, plus everything else in
// the order it was written.
type invocation struct {
	contextDir string
	dockerfile string
	timeout    time.Duration
	args       []string
}

// errHelp is a leading (or any) -h/--help: a help request, not a usage error. It is handled here
// rather than passed through because the executor's own help would cost a queue slot and a whole
// streamed context to print.
var errHelp = errors.New("help requested")

// parse reads the client's own three flags out of argv and leaves the rest untouched. Every form
// pflag accepts is read, because the executor reads them all and a form the client missed would tar
// a different directory than the one the build uses.
func parse(argv []string) (invocation, error) {
	inv := invocation{timeout: DefaultTimeout}
	for i := 0; i < len(argv); i++ {
		arg := argv[i]
		if arg == "-h" || arg == "--help" {
			return invocation{}, errHelp
		}
		if name := refusedFlag(arg); name != "" {
			return invocation{}, fmt.Errorf("%s writes a file in the image builder, which this container cannot read and the builder deletes before the next build; push the image or use --no-push instead", name)
		}
		if value, consumed, ok := flagValue(argv, i, "--context", "-c"); ok {
			if value == "" {
				return invocation{}, errors.New("--context needs the directory to send")
			}
			inv.contextDir, i = value, i+consumed-1
			continue
		}
		if value, consumed, ok := flagValue(argv, i, "--dockerfile", "-f"); ok {
			if value == "" {
				return invocation{}, errors.New("--dockerfile needs a path inside the build context")
			}
			inv.dockerfile, i = value, i+consumed-1
			continue
		}
		if value, consumed, ok := flagValue(argv, i, "--timeout", ""); ok {
			seconds, err := strconv.Atoi(value)
			if err != nil || seconds < 0 {
				return invocation{}, fmt.Errorf("--timeout takes a whole number of seconds, not %q", value)
			}
			inv.timeout, i = time.Duration(seconds)*time.Second, i+consumed-1
			continue
		}
		inv.args = append(inv.args, arg)
	}
	return inv, nil
}

// refusedFlag names the output-file flag args[i] carries, in either the separate-value or the
// `=`-joined form, and empty when it carries none.
func refusedFlag(arg string) string {
	for _, name := range refusedFlags {
		if arg == name || strings.HasPrefix(arg, name+"=") {
			return name
		}
	}
	return ""
}

// flagValue reads the value of the long (or shorthand) flag at args[i] in every form pflag accepts —
// `--name value`, `--name=value`, `-s value`, `-s=value`, `-svalue` — and reports how many argv
// elements it consumed. short may be empty for a flag that has no shorthand.
func flagValue(args []string, i int, long, short string) (value string, consumed int, ok bool) {
	arg := args[i]
	switch {
	case arg == long, short != "" && arg == short:
		if i+1 >= len(args) {
			return "", 1, true
		}
		return args[i+1], 2, true
	case strings.HasPrefix(arg, long+"="):
		return strings.TrimPrefix(arg, long+"="), 1, true
	case short != "" && strings.HasPrefix(arg, short):
		return strings.TrimPrefix(strings.TrimPrefix(arg, short), "="), 1, true
	}
	return "", 0, false
}

// plan is the resolved build: the real directory to tar, the dockerfile relative to it, the arguments
// that cross to the daemon, and the queue bound.
type plan struct {
	contextDir string
	dockerfile string
	argv       []string
	timeout    time.Duration
}

// resolve turns the parsed invocation into the plan. The context is resolved to a real directory —
// the packer's walk follows no symlink, its own root included — and the dockerfile to a path relative
// to it, which is both what the packer needs to find the right ignore file and what the daemon
// rewrites into builder space.
func resolve(d Deps, inv invocation) (plan, error) {
	here, err := filepath.EvalSymlinks(d.Pwd)
	if err != nil {
		return plan{}, fmt.Errorf("resolve the working directory %s: %w", d.Pwd, err)
	}

	dir := here
	if inv.contextDir != "" {
		dir, err = filepath.EvalSymlinks(absFrom(here, inv.contextDir))
		if err != nil {
			return plan{}, fmt.Errorf("resolve the build context %s: %w", inv.contextDir, err)
		}
	}
	info, err := os.Stat(dir)
	if err != nil {
		return plan{}, fmt.Errorf("read the build context %s: %w", dir, err)
	}
	if !info.IsDir() {
		return plan{}, fmt.Errorf("the build context %s is not a directory", dir)
	}

	rel, err := resolveDockerfile(here, dir, inv.dockerfile)
	if err != nil {
		return plan{}, err
	}

	// What crosses is the executor's ARGUMENTS, not a command: the daemon prepends /kaniko/executor
	// and the chart's flags and appends its own --context/--dockerfile rewrites. The dockerfile rides
	// through as the context-relative value the daemon rewrites; --context does not ride at all, since
	// the only context is the stream.
	argv := make([]string, 0, len(inv.args)+1)
	argv = append(argv, inv.args...)
	argv = append(argv, "--dockerfile="+rel)
	return plan{contextDir: dir, dockerfile: rel, argv: argv, timeout: inv.timeout}, nil
}

// resolveDockerfile finds the dockerfile and returns its context-relative path, applying kaniko's own
// resolution order — the literal path against the process cwd first, then against the context root —
// while the tree is still here to resolve it against. The path must be INSIDE the context: the
// builder sees nothing but the stream, so a dockerfile outside it could not be read there whatever
// kaniko's own `dir://` behaviour allowed.
//
// This existence check is the client's rather than the daemon's, and deliberately: the executor
// unpacks the context itself, after the daemon has already spawned it, so a pre-exec stat in the
// builder would fail on every build. Here it costs no queue wait and names a path the caller knows.
func resolveDockerfile(here, contextDir, value string) (string, error) {
	if value == "" {
		value = defaultDockerfile
	}
	candidates := []string{absFrom(contextDir, value)}
	if !filepath.IsAbs(value) && here != contextDir {
		candidates = []string{absFrom(here, value), candidates[0]}
	}
	for _, path := range candidates {
		if _, err := os.Lstat(path); err != nil {
			continue
		}
		rel, err := filepath.Rel(contextDir, path)
		if err != nil || !filepath.IsLocal(rel) {
			continue
		}
		return filepath.ToSlash(rel), nil
	}
	return "", fmt.Errorf("no dockerfile inside the build context %s (looked at %s)", contextDir, strings.Join(candidates, " and "))
}

// absFrom resolves a possibly-relative path against base.
func absFrom(base, path string) string {
	if filepath.IsAbs(path) {
		return filepath.Clean(path)
	}
	return filepath.Join(base, path)
}

// build takes the builder's queue slot, streams the context into it and returns the process exit
// code. Everything about its ordering is R8/R10/R18; see the package comment.
func build(d Deps, p plan) int {
	reader, writer, err := os.Pipe()
	if err != nil {
		fmt.Fprintln(d.Err, "kaniko: could not open the context pipe:", err)
		return exitTransport
	}

	cmd := execsock.Command{Argv: p.argv, Stdin: reader, Stdout: d.Stdout, Stderr: d.Stderr}
	if p.timeout > 0 {
		cmd.StartDeadline = time.Now().Add(p.timeout)
	}
	sess, startErr := execsock.Start(d.Socket, cmd)
	// The daemon holds the build's copy of the read end from here on; this one goes immediately or the
	// pipe never widows and the packer below blocks forever on a build that has already died.
	_ = reader.Close()
	if startErr != nil {
		_ = writer.Close()
		return startFailure(d, p, startErr)
	}
	defer func() { _ = sess.Close() }()

	// The clock starts HERE, after the queue slot was granted: a build that waited two minutes for the
	// builder must not report a two-minute send.
	fmt.Fprintln(d.Err, "Sending context...")
	started := time.Now()
	packed := make(chan error, 1)
	go func() {
		report, err := buildctx.Pack(writer, p.contextDir, p.dockerfile)
		_ = writer.Close()
		if err == nil {
			// A SUCCESS line, landing whenever the stream finishes — which is after the executor has
			// started, so it may interleave with its logging. The headline is the UNCOMPRESSED size,
			// because that is the quantity a better .dockerignore shrinks.
			fmt.Fprintf(d.Err, "Sent %s of context in %.1fs (%s compressed)\n",
				humanBytes(report.Uncompressed), time.Since(started).Seconds(), humanBytes(report.Compressed))
		}
		packed <- err
	}()

	st, waitErr := sess.Wait()
	packErr := <-packed
	if waitErr != nil {
		fmt.Fprintln(d.Err, "kaniko: the image builder's transport failed:", waitErr)
		return exitTransport
	}
	// EPIPE means the build ended before the context finished crossing — the build's status is the
	// answer, and the send was not a completed one.
	if packErr != nil && !errors.Is(packErr, syscall.EPIPE) {
		fmt.Fprintln(d.Err, "kaniko:", packErr)
		return exitSetup
	}
	if st.Signaled {
		return 128 + st.Signal
	}
	return st.Code
}

// startFailure maps a failed start to its designed message and exit code. Three of these shapes are
// the ones an agent has to be able to act on without reading any code: the queue timeout, a builder
// that is not accepting connections, and a request the daemon refused.
func startFailure(d Deps, p plan, err error) int {
	switch {
	case errors.Is(err, os.ErrDeadlineExceeded):
		// This message is the ENTIRE mechanism by which an agent recovers, so it says what is happening
		// and what to do about it (ruling 3).
		fmt.Fprintf(d.Err, "kaniko: another build is in progress and did not finish within %ds; the image builder runs one build at a time, so retry later or wait longer with --timeout <seconds>\n",
			int(p.timeout.Seconds()))
		return exitSetup
	case errors.Is(err, syscall.ECONNREFUSED), errors.Is(err, fs.ErrNotExist):
		// The socket file lives in an emptyDir that outlives the builder container, so a restart leaves
		// it behind and a dial gets ECONNREFUSED rather than "no such file"; a builder that has never
		// bound yet gives the latter. Both mean the same thing to the caller.
		fmt.Fprintln(d.Err, "kaniko: the image builder is not accepting connections (its container is starting or restarting); retry in a moment")
		return exitSetup
	}
	var refused *execsock.Failure
	if errors.As(err, &refused) {
		if refused.Reason == execsock.FailSetup {
			fmt.Fprintf(d.Err, "kaniko: the image builder refused the build: %s\n", refused.Message)
			return exitSetup
		}
		fmt.Fprintf(d.Err, "kaniko: the image builder could not start the executor: %s\n", refused.Message)
		return exitStart
	}
	fmt.Fprintln(d.Err, "kaniko: the image builder's transport failed:", err)
	return exitTransport
}

// humanBytes renders a byte count the way the transfer report reads it: binary units, one decimal
// past a kibibyte.
func humanBytes(n int64) string {
	const unit = 1024
	if n < unit {
		return fmt.Sprintf("%d B", n)
	}
	div, exp := int64(unit), 0
	for m := n / unit; m >= unit; m /= unit {
		div *= unit
		exp++
	}
	return fmt.Sprintf("%.1f %ciB", float64(n)/float64(div), "KMGT"[exp])
}

// Usage is the client's own help. It is rendered here rather than passed to the executor because
// printing the executor's help would cost a queue slot and a whole streamed context.
func Usage() string {
	return `Usage: kaniko [flags] --destination <image>

Build a container image in this environment's image builder. The build context is tarred
in this container and streamed to the builder, which mounts nothing else — so everything
the Dockerfile reads must live under the context, and a .dockerignore is what keeps the
transfer small.

Flags the client owns:
  -c, --context <dir>       the directory to send (default: the current directory)
  -f, --dockerfile <path>   the dockerfile inside it (default: Dockerfile)
      --timeout <seconds>   how long to wait for the builder, which runs one build at a
                            time (default: ` + strconv.Itoa(int(DefaultTimeout.Seconds())) + `; 0 waits forever)

Every other flag goes to /kaniko/executor unchanged, except the ones that write a file
in the builder — --tar-path, --tarPath, --digest-file, --image-name-with-digest-file,
--image-name-tag-with-digest-file and --oci-layout-path — which are refused: this
container cannot read what they write, and the builder deletes it before the next build.
`
}

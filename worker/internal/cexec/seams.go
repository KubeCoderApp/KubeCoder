package cexec

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"sync"
	"syscall"

	"golang.org/x/term"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/util/httpstream"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/remotecommand"
)

// namespaceFile is the standard ServiceAccount-mount namespace file. rest.InClusterConfig() reads
// the token + CA + API-server host from the same mount but carries NO namespace, so cexec reads
// the namespace explicitly here (D079/§2 discovery).
const namespaceFile = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"

// DefaultToolActivationJSON is the controller-projected activation file's default path (D117), used
// when KUBECODER_TOOL_ACTIVATION_JSON is unset — mirroring how config.Load defaults KUBECODER_ENV_JSON.
const DefaultToolActivationJSON = "/etc/kubecoder/tool-activation.json"

// NewDeps wires the PRODUCTION seams — the single production-only exec/terminal seam (A6). This is
// the ONLY file that imports k8s.io/* and golang.org/x/term: rest.InClusterConfig(), the explicit
// SA-mount namespace read, the typed clientset → pods/exec URL, the WebSocket-preferred /
// SPDY-fallback executor, local raw-mode (term.MakeRaw/Restore), the initial-size +
// SIGWINCH→TerminalSizeQueue wiring, and the stream attach. The decision logic in cexec.go +
// grammar.go is what tests cover; these seams need a real TTY + a real API server + a sibling
// container and are exercised only by live validation (LV — matching the docs/testing.md
// validation boundary).
func NewDeps() Deps {
	return Deps{
		Stdin:      os.Stdin,
		Out:        os.Stdout,
		Err:        os.Stderr,
		Term:       detectTerm,
		Env:        environMap(),
		Pwd:        getwd(),
		Home:       os.Getenv("HOME"),
		PodName:    func() (string, error) { return os.Getenv("POD_NAME"), nil },
		Namespace:  readNamespace,
		Activation: readActivation,
		Probe:      probeExec,
		ConfigOK: func() error {
			_, err := rest.InClusterConfig()
			return err
		},
		Exec: attachExec,
	}
}

// readActivation is the production Activation seam: it reads the controller-projected activation file
// (KUBECODER_TOOL_ACTIVATION_JSON, default DefaultToolActivationJSON) and returns (bytes,true) on a
// successful read or (nil,false) on ANY read error — absent or unreadable → the empty-map/proceed
// path (A4). The bytes are parsed by the pure parseActivation; a present-but-malformed (incl. empty)
// file surfaces as a setup error there, not here.
func readActivation() ([]byte, bool) {
	path := os.Getenv("KUBECODER_TOOL_ACTIVATION_JSON")
	if path == "" {
		path = DefaultToolActivationJSON
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, false
	}
	return b, true
}

// detectTerm reports whether the local stdin AND stdout are TTYs (the WK-03 default needs both —
// the sessioncli isTTY idiom checks stdin only).
func detectTerm() TermState {
	return TermState{
		StdinTTY:  term.IsTerminal(int(os.Stdin.Fd())),
		StdoutTTY: term.IsTerminal(int(os.Stdout.Fd())),
	}
}

// environMap snapshots the process environment as a map for the env mirror (forwardEnv filters it
// against the denylist; this is the injected source the pure function never reads directly — A6).
func environMap() map[string]string {
	pairs := os.Environ()
	m := make(map[string]string, len(pairs))
	for _, p := range pairs {
		for i := 0; i < len(p); i++ {
			if p[i] == '=' {
				m[p[:i]] = p[i+1:]
				break
			}
		}
	}
	return m
}

// getwd returns the working directory, or empty (which the cwd-mirror logic treats as a dev-only
// path → home fallback) if it cannot be read.
func getwd() string {
	wd, err := os.Getwd()
	if err != nil {
		return ""
	}
	return wd
}

// readNamespace reads the SA-mount namespace file explicitly (InClusterConfig carries none). The
// contents are TrimSpace'd so a stray trailing newline cannot turn a valid namespace into a
// malformed exec URL (which would surface as a confusing 125 transport error rather than an
// obvious setup error). An empty value or a read error is a setup error (255) surfaced by Run.
func readNamespace() (string, error) {
	b, err := os.ReadFile(namespaceFile)
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(b)), nil
}

// attachExec is the production exec attach (LV-only): it builds the WebSocket-preferred /
// SPDY-fallback executor against the pod/exec subresource, enters local raw mode for an
// interactive PTY session (restoring on EVERY exit path — V15), wires the initial size +
// SIGWINCH→TerminalSizeQueue (A7), and streams. The ctx is cancelled by Run on every exit path.
func attachExec(ctx context.Context, plan ExecPlan, stdin io.Reader, stdout, stderr io.Writer) error {
	cfg, err := rest.InClusterConfig()
	if err != nil {
		return err
	}
	clientset, err := kubernetes.NewForConfig(cfg)
	if err != nil {
		return err
	}

	req := clientset.CoreV1().RESTClient().Post().
		Resource("pods").
		Name(plan.Pod).
		Namespace(plan.Namespace).
		SubResource("exec").
		VersionedParams(&corev1.PodExecOptions{
			Container: plan.Container,
			Command:   plan.Command,
			Stdin:     plan.Stdin,
			Stdout:    true,
			// On a TTY the remote merges stderr onto the stdout stream; off a TTY stderr is separate.
			Stderr: !plan.TTY,
			TTY:    plan.TTY,
		}, scheme.ParameterCodec)

	exec, err := newFallbackExecutor(cfg, req.URL())
	if err != nil {
		return err
	}

	opts := remotecommand.StreamOptions{
		Stdin:  stdin,
		Stdout: stdout,
		Stderr: stderr,
		Tty:    plan.TTY,
	}
	// On a TTY the remote manages stdout+stderr over the single stdout stream.
	if plan.TTY {
		opts.Stderr = nil
	}

	// The cancelable child ctx is FUNCTION-scoped (not block-scoped) so BOTH the SIGWINCH size
	// queue (newSizeQueue) and the stream attach (StreamWithContext) below consume the SAME
	// cancelable context that the signal-path cleanup's cancel() cancels — that is what delivers
	// AC-2 (a local terminating signal cancels the running exec stream before os.Exit). The
	// deferred cancel() also fires on every normal/error RETURN, so the SIGWINCH watcher and the
	// signal-watcher goroutines tear down and nothing leaks.
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()

	// V15 local raw mode: for an interactive PTY session put the LOCAL controlling terminal into
	// raw mode and RESTORE on ALL exit paths. The Restore defer is registered ONLY after a
	// successful MakeRaw — a failed MakeRaw captured no prior state, so it registers no restore and
	// proceeds without raw (fidelity degraded, not fatal). There is no bare os.Exit between MakeRaw
	// and the deferred restore on the normal/error RETURN paths; the exit code returns to main,
	// which calls os.Exit AFTER the deferred restore has run.
	//
	// The deferred restore + the deferred ctx-cancel above cover only RETURNS. Go runs no defers
	// when an unhandled signal kills the process, so a SIGINT/SIGTERM/SIGHUP arriving mid-session
	// would otherwise leave the terminal raw and the stream uncancelled. The signal guard below
	// closes that gap for interactive raw-mode sessions: on the first such signal it restores the
	// terminal, cancels the exec stream (via the function-scoped cancel above), and exits 128+N —
	// the same restore-on-signal behaviour `kubectl exec -it` provides (A7 stays LOCAL: the signal
	// is NOT forwarded to the remote process). A sync.Once makes the signal-path and the
	// deferred-return-path cleanups idempotent. The guard is scoped to plan.TTY only —
	// non-TTY/batch invocations keep default signal semantics.
	if plan.TTY {
		fd := int(os.Stdin.Fd())
		oldState, rawErr := term.MakeRaw(fd)
		if rawErr != nil {
			fmt.Fprintln(stderr, "cexec: could not set raw mode (terminal fidelity degraded):", rawErr)
		} else {
			restore := func() { _ = term.Restore(fd, oldState) }
			defer restore()

			var once sync.Once
			cleanup := func() { once.Do(func() { restore(); cancel() }) }

			sigCh := make(chan os.Signal, 1)
			signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
			go func() {
				<-ctx.Done()
				signal.Stop(sigCh)
			}()
			go watchTerminatingSignal(sigCh, ctx.Done(), cleanup, func(sig os.Signal) {
				os.Exit(signalExitCode(sig))
			})
		}

		opts.TerminalSizeQueue = newSizeQueue(ctx)
	}

	return exec.StreamWithContext(ctx, opts)
}

// signalExitCode maps a terminating signal to the conventional 128+N shell exit code (the code a
// POSIX shell reports for a command killed by signal N). cexec uses os.Exit(128+N) on the
// signal-induced path rather than re-raising the default handler so the deterministic mapping (and
// the guaranteed prior terminal-restore + ctx-cancel) hold without rearming a now-restored terminal
// to a fatal default handler. A non-syscall.Signal (never produced by signal.Notify here) falls
// back to the bare 128 base.
func signalExitCode(sig os.Signal) int {
	if s, ok := sig.(syscall.Signal); ok {
		return 128 + int(s)
	}
	return 128
}

// newFallbackExecutor builds the WebSocket-preferred / SPDY-fallback executor (A5/§6): WebSocket
// is tried first; on an upgrade failure it falls back to SPDY. Both constructors live in the same
// tools/remotecommand package, so the fallback needs no extra dependency.
func newFallbackExecutor(cfg *rest.Config, u *url.URL) (remotecommand.Executor, error) {
	ws, err := remotecommand.NewWebSocketExecutor(cfg, "GET", u.String())
	if err != nil {
		return nil, err
	}
	spdy, err := remotecommand.NewSPDYExecutor(cfg, "POST", u)
	if err != nil {
		return nil, err
	}
	return remotecommand.NewFallbackExecutor(ws, spdy, func(err error) bool {
		return httpstream.IsUpgradeFailure(err)
	})
}

// probeExec is the production Probe seam (LV-only): the on-connect preflight round-trip (WK-04). It
// reuses the same WebSocket-preferred / SPDY-fallback executor as attachExec but non-TTY with no
// stdin, streaming the probe's stdout into a buffer that the pure parseProbe reads — so it enters
// NONE of attachExec's TTY-only raw-mode / signal-watcher / SIGWINCH machinery and adds no
// background goroutine. A non-nil error (transport/timeout) is advisory (preflight warns + proceeds).
func probeExec(ctx context.Context, req ProbeRequest) (string, error) {
	cfg, err := rest.InClusterConfig()
	if err != nil {
		return "", err
	}
	clientset, err := kubernetes.NewForConfig(cfg)
	if err != nil {
		return "", err
	}

	r := clientset.CoreV1().RESTClient().Post().
		Resource("pods").
		Name(req.Pod).
		Namespace(req.Namespace).
		SubResource("exec").
		VersionedParams(&corev1.PodExecOptions{
			Container: req.Container,
			Command:   req.Command,
			Stdin:     false,
			Stdout:    true,
			Stderr:    true,
			TTY:       false,
		}, scheme.ParameterCodec)

	exec, err := newFallbackExecutor(cfg, r.URL())
	if err != nil {
		return "", err
	}

	var stdout bytes.Buffer
	if err := exec.StreamWithContext(ctx, remotecommand.StreamOptions{
		Stdout: &stdout,
		Stderr: io.Discard,
	}); err != nil {
		return "", err
	}
	return stdout.String(), nil
}

// sizeQueue feeds the initial terminal size then a new size on each SIGWINCH to the
// remotecommand TerminalSizeQueue (A7: SIGWINCH→resize only; no SIGINT/SIGTERM forwarding). It
// stops (Next returns nil) when the stream ctx is cancelled — which Run does on every exit path,
// so the SIGWINCH watcher tears down and nothing leaks.
type sizeQueue struct {
	ctx    context.Context
	sigCh  chan os.Signal
	primed bool
}

func newSizeQueue(ctx context.Context) *sizeQueue {
	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGWINCH)
	q := &sizeQueue{ctx: ctx, sigCh: sigCh}
	go func() {
		<-ctx.Done()
		signal.Stop(sigCh)
		close(sigCh)
	}()
	return q
}

func (q *sizeQueue) Next() *remotecommand.TerminalSize {
	if !q.primed {
		q.primed = true
		if sz := currentSize(); sz != nil {
			return sz
		}
	}
	for {
		select {
		case <-q.ctx.Done():
			return nil
		case _, ok := <-q.sigCh:
			if !ok {
				return nil
			}
			if sz := currentSize(); sz != nil {
				return sz
			}
		}
	}
}

// currentSize reads the local stdout terminal dimensions, or nil if they cannot be read.
func currentSize() *remotecommand.TerminalSize {
	w, h, err := term.GetSize(int(os.Stdout.Fd()))
	if err != nil {
		return nil
	}
	return &remotecommand.TerminalSize{Width: uint16(w), Height: uint16(h)}
}

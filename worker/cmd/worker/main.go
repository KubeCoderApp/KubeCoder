// Command worker is the single static Go binary that selects its mode from its argv[0] basename
// (D125): invoked as `worker` it runs the env server (the daemon); invoked as `cexec` it is the
// cexec short-circuit; invoked under any other name (canonically `kc`) it is the user-facing
// connect/exec CLI. dispatch (below) owns that selection.
//
// As the daemon, the worker loads the per-env input, kicks off setup in the background, serves the
// control API on the private control port (surface ③) plus the unauthenticated localhost sub-path
// (127.0.0.1:44556) plus the loopback MCP server, and holds the pod open until SIGTERM/SIGINT. Both
// the surface-③ and the localhost sub-path expose the launch-cwd candidate list (the folders
// carrying a tracked CLAUDE.md across the configured repo dirs) from a shared HEAD-keyed discoverer
// (D104). The `worker` invocation name is the ONLY one that serves — it does not parse subcommands
// and it never prints help.
//
// The `kc` commands are short-lived foreground CLIs that exit their own code: the `session`
// category (`create` starts a fresh session, `reconnect` — and bare `kc session` — opens the
// interactive picker, `attach <name>` non-interactively attaches the exactly-named live tmux
// session the VS Code session-restore extension's terminals reopen, never creating it); the `env`
// category (`env sync` reconciles this pod's own env, `env rename` changes its display name); and `cexec
// <container> <cmd…>`, which execs into a sibling container in the same pod (the cexec package) and
// exits the remote code. cexec is ALSO reached via the slice-017 `cexec` symlink (when
// basename(argv[0]) is `cexec`), with the container as the first arg after argv[0] — a pre-cobra
// short-circuit (isCexecSymlink). Bare `kc` prints help and exits 0; it never serves. The
// worker itself writes no tasks file.
package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/capability"
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/cwds"
	"github.com/pvginkel/KubeCoder/worker/internal/envname"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
	"github.com/pvginkel/KubeCoder/worker/internal/mcp"
	"github.com/pvginkel/KubeCoder/worker/internal/notify"
	"github.com/pvginkel/KubeCoder/worker/internal/opensession"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/server"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
	"github.com/pvginkel/KubeCoder/worker/internal/setup"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
)

// shutdownTimeout bounds the graceful http.Server.Shutdown; the kubelet default 30s grace is
// ample for the sub-second registry persist plus draining in-flight requests.
const shutdownTimeout = 10 * time.Second

func main() {
	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelInfo})))
	dispatch(os.Args)
}

// dispatch selects the worker's mode from argv[0]'s basename (D125) and routes through the shared
// `exit`/`runServe`/`cexecRun` seams, so all three modes are unit-testable without a real bind. It
// is extracted from main() (which passes os.Args) so tests can drive it with explicit argv.
func dispatch(argv []string) {
	// cexec symlink short-circuit (D079): checked BEFORE the basename switch and cobra, because the
	// symlink argv carries the container as the first arg after argv[0] with no command token, so
	// cobra would misresolve it. The post-argv[0] args (argv[1:]) flow verbatim to cexec.Run.
	if len(argv) > 0 && isCexecSymlink(argv[0]) {
		exit(cexecRun(cexecDeps(), argv[1:]))
		return
	}

	// An empty argv (only reachable from a test) cannot index argv[0]; fall through to the CLI arm
	// (it never serves) rather than panic. filepath.Base("") is "." for a present-but-empty argv[0].
	name := ""
	if len(argv) > 0 {
		name = filepath.Base(argv[0])
	}

	// The `worker` invocation name is the ONLY one that serves — an exact ==, never a prefix, so an
	// unknown basename can never fall through to the daemon (footgun-safe reading of D125). It does
	// not build cobra, parse subcommands, or print help; trailing args are ignored. A run() error
	// maps to exit 1 EXPLICITLY (these lines moved verbatim off the deleted `serve` RunE), so the
	// serve→1 contract can never collapse into cobra's usage→2 path.
	if name == "worker" {
		if err := runServe(); err != nil {
			slog.Error("worker failed", "error", err)
			exit(1)
			return
		}
		exit(0)
		return
	}

	// Any other basename (canonically `kc`) → the connect/exec cobra tree. Every ACTION command
	// os.Exits its own code from inside RunE (via the exit seam), so control returns here for ONLY
	// two cobra-handled paths:
	//   - a non-nil error → a cobra usage/resolution error (unknown command, bad flag, an Args
	//     validator failure); cobra has already printed the error + usage to stderr → exit 2.
	//   - a nil error → cobra rendered help (bare `kc`, the `help` command, any `--help`/`-h`, or a
	//     memberless category parent) → exit 0.
	// The command-specific 3/125/255/remote codes are surfaced from RunE before control ever reaches
	// here, so they can never collapse into this generic usage path.
	if err := newRootCmd().Execute(); err != nil {
		exit(2)
		return
	}
	exit(0)
}

func run() error {
	cfg, err := config.Load(config.Environ())
	if err != nil {
		return err
	}

	// Establish the per-pod env-name file before serving (cosmetic, NON-fatal, every startup, not a
	// gating BuildSteps step): /run is per-pod and cleared on restart, so the file is (re)written
	// when a name is set and removed when unset, feeding the in-pod shell prompt.
	establishEnvName(cfg)

	runner := wexec.OSRunner{}
	// The standalone in-memory session-report holder (slice 044): the SessionStart hook POSTs a
	// started-session report to the localhost surface, the manager folds it into the registry, and
	// the claudeCode status derivation reads resumedFrom from it. It is constructed ONCE here and the
	// SAME instance is threaded into both the manager (the folds) and the claude-code capability (the
	// resumedFrom read) — it is not a private manager field. The registry is the sole durable occupant
	// of the private state dir.
	reportHolder := session.NewReportHolder()
	sessions := session.NewManager(cfg, setup.NewLauncher(cfg, runner), reportHolder)
	hub := notify.New()
	// The shared, payload-less status-changed freshness closure (D126, completing D097): forwarded on
	// the SINGLE notification hub and injected into all three /status producers below (session manager,
	// code tunnel, setup-status holder) so every change to the /status document pokes the controller to
	// re-read it. It is DISTINCT from the open-session hub — that stays a separate typed channel (WK-05).
	sig := statusSignal(hub, cfg.Env.EnvId)
	// The SECOND hub: the open-session push channel (D103), DISTINCT from the controller's
	// /notifications hub (WK-05). server.NewLocal's SSE route + open-existing route reach it via
	// rt.OpenSession; the manager Forwards a signal on create / open-existing via the field-injected
	// setter (NewManager's signature stays stable).
	openHub := opensession.New()
	sessions.SetOpenSignaler(openHub)
	sessions.SetStatusSignal(sig)
	// The launch-cwd discoverer (D104): scans the configured repo dirs for tracked-CLAUDE.md
	// candidates over the same git runner, caching per folder by HEAD; served by both candidate
	// endpoints (surface-③ GET /sessions/cwds + localhost GET /local/sessions/cwds).
	cwdLister := cwds.New(cfg, runner)
	// Hoist the tunnel into a local so its status-changed setter can be wired: the runtime.CodeTunnel
	// interface deliberately does not expose SetStatusSignal (a production-only seam, like the
	// manager's), so the concrete *capability.CodeTunnel is needed here to inject the shared closure.
	tunnel := capability.NewCodeTunnel(cfg)
	tunnel.SetStatusSignal(sig)
	rt := runtime.New(cfg, capability.NewClaudeCode(cfg, reportHolder), tunnel, sessions, hub, openHub, cwdLister)
	// The setup-status holder is created inside runtime.New; wire its status-changed fire so every
	// advisory publish pokes the controller (the fire now lives in the holder, not in RunAdvisorySetup).
	rt.SetupStatus.SetSignal(sig)

	steps := setup.BuildSteps(rt, runner)
	names := make([]string, len(steps))
	for i, s := range steps {
		names[i] = s.Name
	}
	rt.SetupState = setupstate.New(names)

	// Background goroutines share one context cancelled on shutdown so they stop cleanly.
	bgCtx, stopBG := context.WithCancel(context.Background())
	defer stopBG()

	// Setup shells out to git/tmux/the VS Code CLI; run it off the request path so the API
	// (and the /readyz progress it reports) stays responsive while bring-up proceeds. The
	// launch-claude step restores the whole registry.
	go setupstate.RunSetup(steps, rt.SetupState)

	// The advisory apt+setup-command sequence runs in its own background goroutine, decoupled
	// from readiness (slice 005): the env reaches Ready independent of it, and a setup failure
	// is recorded in the status block but never gates /readyz. It honours bgCtx for shutdown.
	go setup.RunAdvisorySetup(bgCtx, cfg, runner, rt.SetupStatus, os.Stdout)

	// The monitor reaps sessions that have ended (remove if still running, keep if was-running).
	go sessions.RunMonitor(bgCtx)

	// streamCtx is the shared cancellable base context installed as BaseContext (below) on all
	// three http.Server literals, so every request's r.Context() on any of the three listeners is
	// a child of it. Cancelling it at SIGTERM marks every in-flight request Done simultaneously,
	// letting the two long-lived SSE handlers (notifyHandler/openEventsHandler, which already
	// select on r.Context().Done()) and the MCP SDK's hanging GET (which does the same internally)
	// exit promptly instead of waiting for the remote client to disconnect — fixing graceful
	// shutdown always burning the full grace window (card #91). defer cancelStreams() immediately,
	// mirroring defer stopBG() above, so go vet's lostcancel check is satisfied on the early-return
	// path below (a mcp.NewHandler failure) before serveLoop is ever reached.
	streamCtx, cancelStreams := context.WithCancel(context.Background())
	defer cancelStreams()
	baseContext := func(net.Listener) context.Context { return streamCtx }

	// Surface ③ on the pod IP (token-protected) + the unauthenticated localhost sub-path on a
	// SECOND listener bound to 127.0.0.1:44556 only (the bind is the security boundary, BND-02) +
	// the Claude-facing MCP server on a THIRD listener bound to 127.0.0.1:44557 only (loopback is
	// the security boundary, slice 004/D074).
	mcpHandler, err := mcp.NewHandler(rt)
	if err != nil {
		return err
	}
	srv := &http.Server{Addr: fmt.Sprintf("0.0.0.0:%d", cfg.ControlPort), Handler: server.New(rt), BaseContext: baseContext}
	localSrv := &http.Server{Addr: localclient.LocalAddr, Handler: server.NewLocal(rt), BaseContext: baseContext}
	mcpSrv := &http.Server{Addr: mcp.MCPAddr, Handler: mcpHandler, BaseContext: baseContext}

	slog.Info("worker serving", "env", cfg.Env.EnvId, "port", cfg.ControlPort)
	slog.Info("localhost serving", "addr", localclient.LocalAddr)
	slog.Info("mcp serving", "addr", mcp.MCPAddr, "path", mcp.MCPPath)
	return serveLoop(srv, localSrv, mcpSrv, stopBG, sessions.FlipRunningToWasRunning, cancelStreams, func() { rt.CodeTunnel.Unregister() })
}

// establishEnvName (re)establishes the per-pod /run/kubecoder/env-name file from cfg.EnvName via
// the shared envname helper, reading the cfg.EnvNamePath FIELD (defaulted from envname.DefaultPath,
// overridable by tests). A non-empty name writes the file; an empty name removes it. Any
// mkdir/write/remove failure is NON-fatal — it is logged and swallowed, never returned, so the
// cosmetic file can never brick startup (D-A1). Extracted from run() so the non-fatal contract is
// unit-testable against a t.TempDir() path.
func establishEnvName(cfg *config.Config) {
	var err error
	if cfg.EnvName != "" {
		err = envname.Write(cfg.EnvNamePath, cfg.EnvName)
	} else {
		err = envname.Remove(cfg.EnvNamePath)
	}
	if err != nil {
		slog.Warn("failed to establish env-name file", "error", err)
	}
}

// httpServer is the slice of *http.Server serveLoop drives — extracted so the two-server start
// + graceful-shutdown join + the localhost listener-failure propagation are unit-testable
// without a real bind (TS-09).
type httpServer interface {
	ListenAndServe() error
	Shutdown(ctx context.Context) error
}

// serveLoop starts the three listeners (each on its OWN serveErr channel), then watches a
// SIGTERM/SIGINT signal and ALL three serve channels. A non-ErrServerClosed error from ANY
// listener is fatal — it is returned (the process exits non-zero), symmetric across all three,
// so a 127.0.0.1:44556 (localhost) or 127.0.0.1:44557 (MCP) bind/serve failure is OBSERVED at
// startup rather than silently swallowed until SIGTERM (REQ-28 / slice 004 BND-01). On SIGTERM
// the registry is flipped+persisted, then cancelStreams marks every in-flight request's context
// Done across all three listeners (letting the two long-lived SSE handlers and the MCP SDK's
// hanging GET exit promptly instead of waiting for the remote client to disconnect, card #91),
// then ALL three servers are Shutdown — each with its OWN fresh deadline, so a slow first drain
// cannot starve the others — and FINALLY the best-effort unregister releases the dev-tunnel slot
// (D123) — last so it can never block or fail the rest of teardown. A fatal-listener path returns
// BEFORE any of this, so neither the flip nor the unregister runs there.
func serveLoop(srv, localSrv, mcpSrv httpServer, stopBG func(), flip func() error, cancelStreams func(), unregister func()) error {
	serveErr := make(chan error, 1)
	go func() { serveErr <- srv.ListenAndServe() }()

	serveErr2 := make(chan error, 1)
	go func() { serveErr2 <- localSrv.ListenAndServe() }()

	serveErr3 := make(chan error, 1)
	go func() { serveErr3 <- mcpSrv.ListenAndServe() }()

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)

	select {
	case err := <-serveErr:
		return fatalServeErr(err)
	case err := <-serveErr2:
		// The localhost surface is NOT optional: a bind/serve failure here is fatal, symmetric
		// with serveErr — not swallowed until the next SIGTERM.
		return fatalServeErr(err)
	case err := <-serveErr3:
		// The MCP server is NOT optional either: a bind/serve failure here is fatal, symmetric
		// with the other two listeners.
		return fatalServeErr(err)
	case <-sig:
	}

	// Graceful shutdown ordering (M2, extended): stop the monitor FIRST so no monitor tick
	// overlaps the flip, then flip running->was-running + persist BEFORE teardown, then cancel
	// every in-flight request's context (so the long-lived SSE handlers + the MCP hanging GET
	// unblock and go idle), then shut ALL three servers down gracefully — EACH with its own fresh
	// deadline so a slow first drain cannot starve the others — then return cleanly.
	stopBG()
	if err := flip(); err != nil {
		slog.Error("failed to persist was-running on shutdown", "error", err)
	}

	cancelStreams()

	srvCtx, srvCancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer srvCancel()
	if err := srv.Shutdown(srvCtx); err != nil {
		slog.Error("graceful shutdown error", "error", err)
	}
	localCtx, localCancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer localCancel()
	if err := localSrv.Shutdown(localCtx); err != nil {
		slog.Error("localhost graceful shutdown error", "error", err)
	}
	mcpCtx, mcpCancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer mcpCancel()
	if err := mcpSrv.Shutdown(mcpCtx); err != nil {
		slog.Error("mcp graceful shutdown error", "error", err)
	}
	// Last: release the dev-tunnel registration slot (D123). Best-effort and bounded inside
	// CodeTunnel.Unregister — it neither blocks nor fails the rest of teardown (RE-04).
	unregister()
	return nil
}

// fatalServeErr maps a ListenAndServe result to run()'s return: a clean ErrServerClosed (from a
// Shutdown) is not an error; any other non-nil error is fatal.
func fatalServeErr(err error) error {
	if err != nil && !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}

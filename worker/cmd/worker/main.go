// Command worker is the in-pod KubeCoder worker entrypoint and its connect/exec CLIs, built on a
// cobra command tree (newRootCmd, cli.go). `serve` runs the env server: it loads the per-env
// input, kicks off setup in the background, serves the control API on the private control port
// (surface ③) plus the unauthenticated localhost sub-path (127.0.0.1:44556) plus the loopback MCP
// server, and holds the pod open until SIGTERM/SIGINT. Both the surface-③ and the localhost
// sub-path expose the launch-cwd candidate list (the folders carrying a tracked CLAUDE.md across
// the configured repo dirs) from a shared HEAD-keyed discoverer (D104).
//
// The non-serve commands are short-lived foreground CLIs that exit their own code: the `session`
// category (`create` starts a fresh session, `reconnect` — and bare `worker session` — opens the
// interactive picker, `attach <name>` non-interactively attaches the exactly-named live tmux
// session the VS Code session-restore extension's terminals reopen, never creating it); the `env`
// category (a memberless parent today; later slices add `env sync`/`env rename`); and `cexec
// <container> <cmd…>`, which execs into a sibling container in the same pod (the cexec package) and
// exits the remote code. cexec is ALSO reached via the slice-017 `cexec` symlink (when
// basename(argv[0]) is `cexec`), with the container as the first arg after argv[0] — a pre-cobra
// short-circuit (isCexecSymlink). Bare `worker` prints help and exits 0; it never serves. The
// worker itself writes no tasks file.
package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/capability"
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/cwds"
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

	// cexec symlink short-circuit (WK-07): checked BEFORE building/executing cobra, because the
	// symlink argv carries the container as the first arg after argv[0] with no command token, so
	// cobra would misresolve it. The post-argv[0] args (args[1:]) flow verbatim to cexec.Run.
	if len(os.Args) > 0 && isCexecSymlink(os.Args[0]) {
		exit(cexecRun(cexecDeps(), os.Args[1:]))
		return
	}

	// Build + execute the cobra tree. Every ACTION command os.Exits its own code from inside RunE
	// (via the exit seam), so control returns here for ONLY two cobra-handled paths:
	//   - a non-nil error → a cobra usage/resolution error (unknown command, bad flag, an Args
	//     validator failure); cobra has already printed the error + usage to stderr → exit 2.
	//   - a nil error → cobra rendered help (bare worker, the `help` command, any `--help`/`-h`,
	//     or a memberless category parent) → exit 0.
	// serve→1 and the command-specific 3/125/255/remote codes are surfaced from RunE before control
	// ever reaches here, so they can never collapse into this generic usage path.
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
	// The SECOND hub: the open-session push channel (D103), DISTINCT from the controller's
	// /notifications hub (WK-05). server.NewLocal's SSE route + open-existing route reach it via
	// rt.OpenSession; the manager Forwards a signal on create / open-existing via the field-injected
	// setter (NewManager's signature stays stable).
	openHub := opensession.New()
	sessions.SetOpenSignaler(openHub)
	// The launch-cwd discoverer (D104): scans the configured repo dirs for tracked-CLAUDE.md
	// candidates over the same git runner, caching per folder by HEAD; served by both candidate
	// endpoints (surface-③ GET /sessions/cwds + localhost GET /local/sessions/cwds).
	cwdLister := cwds.New(cfg, runner)
	rt := runtime.New(cfg, capability.NewClaudeCode(cfg, reportHolder), capability.NewCodeTunnel(cfg), sessions, hub, openHub, cwdLister)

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
	go setup.RunAdvisorySetup(bgCtx, cfg, runner, rt.SetupStatus, rt.Notifier, os.Stdout)

	// The monitor reaps sessions that have ended (remove if still running, keep if was-running).
	go sessions.RunMonitor(bgCtx)

	// Surface ③ on the pod IP (token-protected) + the unauthenticated localhost sub-path on a
	// SECOND listener bound to 127.0.0.1:44556 only (the bind is the security boundary, BND-02) +
	// the Claude-facing MCP server on a THIRD listener bound to 127.0.0.1:44557 only (loopback is
	// the security boundary, slice 004/D074).
	mcpHandler, err := mcp.NewHandler(rt)
	if err != nil {
		return err
	}
	srv := &http.Server{Addr: fmt.Sprintf("0.0.0.0:%d", cfg.ControlPort), Handler: server.New(rt)}
	localSrv := &http.Server{Addr: localclient.LocalAddr, Handler: server.NewLocal(rt)}
	mcpSrv := &http.Server{Addr: mcp.MCPAddr, Handler: mcpHandler}

	slog.Info("worker serving", "env", cfg.Env.EnvId, "port", cfg.ControlPort)
	slog.Info("localhost serving", "addr", localclient.LocalAddr)
	slog.Info("mcp serving", "addr", mcp.MCPAddr, "path", mcp.MCPPath)
	return serveLoop(srv, localSrv, mcpSrv, stopBG, sessions.FlipRunningToWasRunning)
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
// the registry is flipped+persisted, then ALL three servers are Shutdown in the same graceful
// step.
func serveLoop(srv, localSrv, mcpSrv httpServer, stopBG func(), flip func() error) error {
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

	// Graceful shutdown ordering (M2): stop the monitor FIRST so no monitor tick overlaps the
	// flip, then flip running->was-running + persist BEFORE teardown, then shut
	// ALL three servers down gracefully, then return cleanly.
	stopBG()
	if err := flip(); err != nil {
		slog.Error("failed to persist was-running on shutdown", "error", err)
	}

	shutCtx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancel()
	if err := srv.Shutdown(shutCtx); err != nil {
		slog.Error("graceful shutdown error", "error", err)
	}
	if err := localSrv.Shutdown(shutCtx); err != nil {
		slog.Error("localhost graceful shutdown error", "error", err)
	}
	if err := mcpSrv.Shutdown(shutCtx); err != nil {
		slog.Error("mcp graceful shutdown error", "error", err)
	}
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

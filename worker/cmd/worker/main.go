// Command worker is the in-pod KubeCoder worker entrypoint: it loads the per-env input,
// kicks off setup in the background, serves the control API on the private control port
// (surface ③) plus the unauthenticated localhost sub-path (127.0.0.1:44556), and holds the
// pod open until SIGTERM/SIGINT.
//
// It also offers four CLI modes: a `reconnect` / `start-session` subcommand (argv[1]) runs the
// matching sessioncli mode and exits its code; an `attach <name>` subcommand attaches the current
// process to the exactly-named live tmux session (waiting for it to appear, never creating it —
// the non-interactive entrypoint the VS Code session-restore extension's terminals run) and exits
// its code; a `cexec <container> <cmd…>` subcommand execs into a sibling container in the same pod
// (the cexec package) and exits the remote code; no/unknown subcommand runs the serve path. The
// cexec mode is ALSO reached via the slice-017 `cexec` symlink (when basename(argv[0]) is
// `cexec`), with the container as the first arg after argv[0]. These subcommands are the
// operator-/extension-invocable connect/exec entrypoints; the worker itself writes no tasks file.
package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/capability"
	"github.com/pvginkel/KubeCoder/worker/internal/cexec"
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
	"github.com/pvginkel/KubeCoder/worker/internal/mcp"
	"github.com/pvginkel/KubeCoder/worker/internal/notify"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/server"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
	"github.com/pvginkel/KubeCoder/worker/internal/sessioncli"
	"github.com/pvginkel/KubeCoder/worker/internal/setup"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
	"github.com/pvginkel/KubeCoder/worker/internal/status"
)

// shutdownTimeout bounds the graceful http.Server.Shutdown; the kubelet default 30s grace is
// ample for the sub-second registry persist plus draining in-flight requests.
const shutdownTimeout = 10 * time.Second

// mode is the worker's invocation mode, classified from argv by dispatch.
type mode int

const (
	modeServe mode = iota
	modeReconnect
	modeStartSession
	modeAttach
	modeCExec
)

// dispatch classifies argv into a mode and, for the arg-bearing modes (cexec / attach), the exact
// post-classification args. The symlink form (basename of argv[0] is `cexec`) is checked FIRST: it
// dispatches to cexec mode with the container as the first arg after argv[0] (args[1:]). Otherwise
// the `reconnect` / `start-session` / `attach` / `cexec` subcommands (keyed on args[1]) are the
// connect/exec-CLI modes — the `worker cexec …` and `worker attach …` forms' args start after the
// subcommand token (args[2:]); anything else (no subcommand or an unknown one) is the serve path.
// Pure (including the arg offset) so it is unit-tested directly; main() acts on its result.
func dispatch(args []string) (mode, []string) {
	if len(args) > 0 && filepath.Base(args[0]) == "cexec" {
		return modeCExec, args[1:]
	}
	if len(args) < 2 {
		return modeServe, nil
	}
	switch args[1] {
	case "reconnect":
		return modeReconnect, nil
	case "start-session":
		return modeStartSession, nil
	case "attach":
		return modeAttach, args[2:]
	case "cexec":
		return modeCExec, args[2:]
	default:
		return modeServe, nil
	}
}

func main() {
	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelInfo})))

	m, cargs := dispatch(os.Args)
	switch m {
	case modeReconnect:
		os.Exit(sessioncli.Reconnect(sessioncli.NewDeps()))
	case modeStartSession:
		os.Exit(sessioncli.StartSession(sessioncli.NewDeps()))
	case modeAttach:
		os.Exit(sessioncli.Attach(sessioncli.NewAttachDeps(), cargs))
	case modeCExec:
		os.Exit(cexec.Run(cexec.NewDeps(), cargs))
	default:
		if err := run(); err != nil {
			slog.Error("worker failed", "error", err)
			os.Exit(1)
		}
	}
}

func run() error {
	cfg, err := config.Load(config.Environ())
	if err != nil {
		return err
	}

	runner := wexec.OSRunner{}
	sessions := session.NewManager(cfg, setup.NewLauncher(cfg, runner))
	hub := notify.New()
	rt := runtime.New(cfg, capability.NewClaudeCode(cfg), capability.NewCodeTunnel(cfg), sessions, hub)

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
	go setup.RunAdvisorySetup(bgCtx, cfg, runner, rt.SetupStatus, rt.Notifier)

	// Keep the ZFS status file current for the controller's archival reconcile (D034).
	status.NewWriter(rt).Start(bgCtx)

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

	// Graceful shutdown ordering (M2): stop the monitor (and writer) FIRST so no monitor tick
	// overlaps the flip, then flip running->was-running + persist BEFORE teardown, then shut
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

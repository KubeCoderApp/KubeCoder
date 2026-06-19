// Command worker is the in-pod KubeCoder worker entrypoint: it loads the per-env input,
// kicks off setup in the background, serves the control API on the private control port
// (surface ③), and holds the pod open until SIGTERM/SIGINT.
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
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/server"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
	"github.com/pvginkel/KubeCoder/worker/internal/setup"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
	"github.com/pvginkel/KubeCoder/worker/internal/status"
)

// shutdownTimeout bounds the graceful http.Server.Shutdown; the kubelet default 30s grace is
// ample for the sub-second registry persist plus draining in-flight requests.
const shutdownTimeout = 10 * time.Second

func main() {
	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelInfo})))

	if err := run(); err != nil {
		slog.Error("worker failed", "error", err)
		os.Exit(1)
	}
}

func run() error {
	cfg, err := config.Load(config.Environ())
	if err != nil {
		return err
	}

	runner := wexec.OSRunner{}
	sessions := session.NewManager(cfg, setup.NewLauncher(cfg, runner))
	rt := runtime.New(cfg, capability.NewClaudeCode(cfg), capability.NewCodeTunnel(cfg), sessions)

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

	// Keep the ZFS status file current for the controller's archival reconcile (D034).
	status.NewWriter(rt).Start(bgCtx)

	// The monitor reaps sessions that have ended (remove if still running, keep if was-running).
	go sessions.RunMonitor(bgCtx)

	addr := fmt.Sprintf("0.0.0.0:%d", cfg.ControlPort)
	srv := &http.Server{Addr: addr, Handler: server.New(rt)}
	serveErr := make(chan error, 1)
	go func() {
		slog.Info("worker serving", "env", cfg.Env.EnvId, "port", cfg.ControlPort)
		serveErr <- srv.ListenAndServe()
	}()

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)

	select {
	case err := <-serveErr:
		if err != nil && !errors.Is(err, http.ErrServerClosed) {
			return err
		}
		return nil
	case <-sig:
	}

	// Graceful shutdown ordering (M2): stop the monitor (and writer) FIRST so no monitor tick
	// overlaps the flip, then flip running->was-running + persist BEFORE teardown, then shut
	// the server down gracefully, then return cleanly.
	stopBG()
	if err := sessions.FlipRunningToWasRunning(); err != nil {
		slog.Error("failed to persist was-running on shutdown", "error", err)
	}

	shutCtx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancel()
	if err := srv.Shutdown(shutCtx); err != nil {
		slog.Error("graceful shutdown error", "error", err)
	}
	return nil
}

// Command worker is the in-pod KubeCoder worker entrypoint: it loads the per-env input,
// kicks off setup in the background, serves the control API on the private control port
// (surface ③), and holds the pod open.
package main

import (
	"fmt"
	"log/slog"
	"net/http"
	"os"

	"github.com/pvginkel/KubeCoder/worker/internal/capability"
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/server"
	"github.com/pvginkel/KubeCoder/worker/internal/setup"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
	"github.com/pvginkel/KubeCoder/worker/internal/status"
)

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

	rt := runtime.New(cfg, capability.NewClaudeCode(cfg), capability.NewCodeTunnel(cfg))

	runner := wexec.OSRunner{}
	steps := setup.BuildSteps(rt, runner)
	names := make([]string, len(steps))
	for i, s := range steps {
		names[i] = s.Name
	}
	rt.SetupState = setupstate.New(names)

	// Setup shells out to git/tmux/the VS Code CLI; run it off the request path so the API
	// (and the /readyz progress it reports) stays responsive while bring-up proceeds.
	go setupstate.RunSetup(steps, rt.SetupState)

	// Keep the ZFS status file current for the controller's archival reconcile (D034).
	status.NewWriter(rt).Start()

	addr := fmt.Sprintf("0.0.0.0:%d", cfg.ControlPort)
	slog.Info("worker serving", "env", cfg.Env.EnvId, "port", cfg.ControlPort)
	return http.ListenAndServe(addr, server.New(rt))
}

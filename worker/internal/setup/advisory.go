package setup

import (
	"context"
	"fmt"
	"io"
	"os"
	"strings"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstatus"

	"log/slog"
)

// outputTailLimit is the max bytes of combined output retained per step (decision 3).
const outputTailLimit = 4096

// aptBin is the elevated apt-get binary path slice 008's NOPASSWD sudo grant covers.
const aptBin = "/usr/bin/apt-get"

// RunAdvisorySetup runs the advisory background setup sequence: apt-get update (exactly once),
// apt-get install -y <packages> (skipped when packages is empty), then each setup: command via
// a shell in the launch cwd. It is decoupled from the readiness machine (slice 005, D068):
// every step is recorded and the sequence continues through failures (decision 2); a non-zero
// exit is advisory and never gates /readyz. The per-step status (Name/Command/OutputTail/Status)
// and the computed overall are published to the holder on every transition so GET /status observes
// the in-progress and completed states; the last publish goes through holder.Finish, which is what
// puts `setupFinal` on the GET /status response the controller acknowledges (slice 155/160). It
// never returns an error.
//
// Cancellation: between steps it checks ctx; on cancellation it stops without launching further
// subprocesses (the holder mutex makes any teardown-time overlap safe regardless).
//
// Each holder publish fires the worker-status freshness signal (status-changed) from inside
// setupstatus.Holder.Replace — coupled to the write, not driven from this call site (D097/D126). The
// signal now covers the WHOLE GET /status document (session/tunnel/setup), so the fire lives in each
// producer's sole state-writer rather than here; the holder's publish-then-fire ordering means the
// controller always re-reads the just-published status. It is fire-and-forget and best-effort (D002):
// with no controller subscribed the hub drops it, and it never blocks, fails, or alters the setup
// sequence.
//
// Each executed step's combined stdout/stderr is also relayed in full and untruncated to relaySink
// (os.Stdout at the production call site — the env pod's dev-container log), framed with a
// self-attributable header/footer (slice 041, R7). This is purely additive to the 4 KiB status tail
// (which stays unchanged) and never gates readiness or alters the sequence; the non-subprocess
// paths (skipped apt-install, missing-cwd recordFailed) have no command output and are not relayed.
func RunAdvisorySetup(ctx context.Context, cfg *config.Config, runner wexec.Runner, holder *setupstatus.Holder, relaySink io.Writer) {
	slog.Info("running advisory setup", "packages", len(cfg.Env.Packages), "setupCommands", len(cfg.Env.Setup))

	var steps []contracts.SetupStep
	// build makes a fresh value the goroutine no longer mutates so readers see a stable snapshot.
	build := func() *contracts.SetupStatus {
		stepsCopy := make([]contracts.SetupStep, len(steps))
		copy(stepsCopy, steps)
		return &contracts.SetupStatus{Overall: computeOverall(stepsCopy), Steps: stepsCopy}
	}
	publish := func() {
		// Replace fires the status-changed freshness poke itself (publish-then-fire), so the
		// controller's reconcile always re-reads the just-published status.
		holder.Replace(build())
	}

	// runStep appends a running step, publishes (overall=running), runs spec, records the
	// outcome + 4 KiB tail, and republishes. Returns immediately if ctx is already cancelled.
	runStep := func(name, command string, spec wexec.Spec) {
		slog.Info("setup step", "step", name)
		steps = append(steps, contracts.SetupStep{Name: name, Command: command, Status: contracts.SetupStepStatusRunning})
		publish()

		out, err := runner.Run(spec)
		i := len(steps) - 1
		steps[i].OutputTail = tail4k(out)
		if err != nil {
			steps[i].Status = contracts.SetupStepStatusFailed
			slog.Warn("setup step failed", "step", name)
		} else {
			steps[i].Status = contracts.SetupStepStatusSucceeded
		}
		relayStepOutput(relaySink, name, command, out, steps[i].Status)
		publish()
	}

	// recordFailed appends an already-failed step (no subprocess) and publishes.
	recordFailed := func(name, command, tail string) {
		steps = append(steps, contracts.SetupStep{
			Name:       name,
			Command:    command,
			OutputTail: tail,
			Status:     contracts.SetupStepStatusFailed,
		})
		publish()
	}

	// Publish an initial running snapshot so the in-progress state is observable from the start.
	publish()

	// Step 1: apt-get update — always (does not use the launch cwd).
	if ctx.Err() != nil {
		return
	}
	runStep("apt-update", "apt-get update", wexec.Spec{Args: []string{"sudo", aptBin, "update"}})

	// Step 2: apt-get install -y <packages> — skipped (no invocation) when packages is empty.
	if ctx.Err() != nil {
		return
	}
	if len(cfg.Env.Packages) == 0 {
		steps = append(steps, contracts.SetupStep{
			Name:    "apt-install",
			Command: "apt-get install -y",
			Status:  contracts.SetupStepStatusSkipped,
		})
		publish()
	} else {
		command := "apt-get install -y " + strings.Join(cfg.Env.Packages, " ")
		args := append([]string{"sudo", aptBin, "install", "-y"}, cfg.Env.Packages...)
		runStep("apt-install", command, wexec.Spec{Args: args})
	}

	// Step 3..n: each setup: command via a shell in the launch cwd as the unprivileged user.
	if len(cfg.Env.Setup) > 0 {
		cwd := cfg.LaunchCwd()
		missingCwd := cwdMissing(cwd)
		env := gitEnv(cfg)
		for i, command := range cfg.Env.Setup {
			if ctx.Err() != nil {
				return
			}
			name := fmt.Sprintf("setup-%d", i+1)
			if missingCwd {
				recordFailed(name, command, fmt.Sprintf("cwd %s does not exist (controller clone missing?)", cwd))
				continue
			}
			runStep(name, command, wexec.Spec{Args: []string{command}, Cwd: cwd, Env: env, Shell: true})
		}
	}

	// The terminal publish goes through Finish, which stores the status and marks the sequence over in
	// one write: `overall` alone cannot carry that fact, since it reads succeeded in every gap between
	// one step's outcome and the next step being appended. Only the paths that reach here have
	// finished — a cancelled sequence returns above and never marks.
	holder.Finish(build())
	slog.Info("advisory setup done", "overall", string(computeOverall(steps)))
}

// computeOverall reduces the per-step statuses to the overall outcome (decision 2): failed if
// any step failed; succeeded if every step succeeded or was skipped; running otherwise (a step
// is still in progress, i.e. the published intermediate snapshots).
func computeOverall(steps []contracts.SetupStep) contracts.SetupStepStatus {
	for _, s := range steps {
		if s.Status == contracts.SetupStepStatusFailed {
			return contracts.SetupStepStatusFailed
		}
	}
	for _, s := range steps {
		if s.Status != contracts.SetupStepStatusSucceeded && s.Status != contracts.SetupStepStatusSkipped {
			return contracts.SetupStepStatusRunning
		}
	}
	return contracts.SetupStepStatusSucceeded
}

// relayStepOutput writes an executed step's combined stdout/stderr in full and untruncated to
// sink (the dev-container log at the production call site), framed with a self-attributable
// header (name + command) and footer (name + outcome) so a block stands on its own regardless of
// how stdout and stderr interleave in the merged container log (slice 041, R7). It frames every
// executed step, including empty-output ones, so the operator sees each step ran. This is a pure
// side-write: it does not affect the status tail, the publish/forward sequence, or readiness.
func relayStepOutput(sink io.Writer, name, command, out string, status contracts.SetupStepStatus) {
	fmt.Fprintf(sink, "===== setup step: %s (%s) — output begins =====\n", name, command)
	io.WriteString(sink, out)
	if !strings.HasSuffix(out, "\n") {
		io.WriteString(sink, "\n")
	}
	fmt.Fprintf(sink, "===== setup step: %s — output end (status: %s) =====\n", name, status)
}

// tail4k keeps the last outputTailLimit bytes of out for human display (omitempty drops an
// empty tail). It is a byte tail, not rune-aware.
func tail4k(out string) string {
	if len(out) <= outputTailLimit {
		return out
	}
	return out[len(out)-outputTailLimit:]
}

// cwdMissing reports whether cwd is absent or not a directory.
func cwdMissing(cwd string) bool {
	info, err := os.Stat(cwd)
	return err != nil || !info.IsDir()
}

package setup

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/projectcli"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstatus"

	"log/slog"
)

// outputTailLimit is the max bytes of combined output retained per step (decision 3).
const outputTailLimit = 4096

// aptBin is the elevated apt-get binary path slice 008's NOPASSWD sudo grant covers.
const aptBin = "/usr/bin/apt-get"

// The pod-start project walk's derived step naming (docs/api/worker-api.md): one
// `project-setup-<repoDir>` step per configured checkout that carries a manifest.
const projectStepPrefix = "project-setup-"

// projectSetupCommand is a walked step's command line: the runnable shell line it is the in-process
// equivalent of, naming the checkout's resolved directory, since `kc project setup` takes no
// directory of its own.
func projectSetupCommand(dir string) string {
	return "cd " + shellQuote(dir) + " && kc project setup"
}

// RunAdvisorySetup runs the advisory background setup sequence: apt-get update (exactly once),
// apt-get install -y <packages> (skipped when packages is empty), then `kc project setup` in each
// configured checkout carrying a manifest, then each setup: command via a shell in the launch cwd.
// It is decoupled from the readiness machine:
// every step is recorded and the sequence continues through failures (decision 2); a non-zero
// exit is advisory and never gates /readyz. The per-step status (Name/Command/OutputTail/Status)
// and the computed overall are published to the holder on every transition so GET /status observes
// the in-progress and completed states; the last publish goes through holder.Finish, which is what
// puts `setupFinal` on the GET /status response. It never returns an error.
//
// The walk and the `setup:` lines after it start only once gitAuthSettled is closed — the gating
// chain's github-auth step settling (setupstate.SetupState.Settled) — so a statement fetching a
// private git dependency runs after the credential that step writes. A failed github-auth settles it
// too. The apt steps before the walk do not wait. The channel is read-only here, so the gating
// chain and /readyz never wait on this sequence.
//
// Cancellation: between steps, and while waiting on gitAuthSettled, it checks ctx; on cancellation
// it stops without launching further subprocesses (the holder mutex makes any teardown-time overlap
// safe regardless).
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
// (which stays unchanged) and never gates readiness or alters the sequence. A step opened by begin
// is relayed even when it runs nothing, as a walked checkout whose lock wait expires or errors
// does; a step recorded without begin is not — the skipped apt-install and the missing-cwd
// recordFailed have no output at all, and a walked checkout's malformed-manifest recordFailed
// carries its parse error to the status tail alone.
func RunAdvisorySetup(ctx context.Context, cfg *config.Config, runner wexec.Runner, holder *setupstatus.Holder, gitAuthSettled <-chan struct{}, relaySink io.Writer) {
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

	// begin appends a running step and publishes (overall=running). The finish it returns records the
	// step's combined output and whether it succeeded — the outcome + 4 KiB tail — relays the output,
	// and republishes.
	begin := func(name, command string) (finish func(out string, ok bool)) {
		slog.Info("setup step", "step", name)
		steps = append(steps, contracts.SetupStep{Name: name, Command: command, Status: contracts.SetupStepStatusRunning})
		publish()

		return func(out string, ok bool) {
			i := len(steps) - 1
			steps[i].OutputTail = tail4k(out)
			if ok {
				steps[i].Status = contracts.SetupStepStatusSucceeded
			} else {
				steps[i].Status = contracts.SetupStepStatusFailed
				slog.Warn("setup step failed", "step", name)
			}
			relayStepOutput(relaySink, name, command, out, steps[i].Status)
			publish()
		}
	}

	// runStep records one step whose work is a single subprocess.
	runStep := func(name, command string, spec wexec.Spec) {
		finish := begin(name, command)
		out, err := runner.Run(spec)
		finish(out, err == nil)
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

	select {
	case <-gitAuthSettled:
	case <-ctx.Done():
		return
	}

	// The `setup:` commands and the walked checkouts' statements share one environment: the worker's
	// own with HOME pinned to the env's home, which decides where their caches and configs land.
	env := gitEnv(cfg)

	// Step 3..n: `kc project setup` in every configured checkout that carries a manifest, so no env
	// needs a `kc project setup` hook of its own. It runs BEFORE the env's own `setup:` lines, so
	// one of those may depend on a sibling checkout's environment already existing. A checkout with
	// no `.kubecoder/project.yaml` contributes no step at all — the way the remote fan-out treats
	// one — and one checkout's failure neither stops the walk nor gates readiness: each checkout is
	// its own advisory step. This is deliberately NOT the remote /projects fan-out
	// (internal/projects), which for `setup` stops at the first failing repo and reports ONE
	// outcome: that surface answers a user-initiated run, where the first error is the answer.
	//
	// A loaded manifest's statements run under the checkout's setup lock (lockCheckoutSetup), taken
	// for every walked checkout since the worker cannot tell a shared one: a second env pod reaching
	// the same working tree waits its turn, then runs its own setup. The step is running while it
	// waits. A wait that expires fails the step with none of its statements run; shutdown during the
	// wait returns with the step left running, as a cancelled sequence leaves it.
	for _, rel := range cfg.Env.RepoDirs {
		if ctx.Err() != nil {
			return
		}
		dir := config.ResolveLaunchCwd(cfg.WorkRoot, rel)
		var transcript bytes.Buffer
		d := projectSetupDeps(dir, runner, env, &transcript)
		m, found, err := projectcli.Load(d)
		if !found {
			continue
		}
		name := projectStepPrefix + rel
		if err != nil {
			recordFailed(name, projectSetupCommand(dir), err.Error())
			continue
		}
		finish := begin(name, projectSetupCommand(dir))
		release, err := lockCheckoutSetup(ctx, dir, &transcript)
		switch {
		case err == nil:
		case ctx.Err() != nil:
			return
		case errors.Is(err, errCheckoutSetupLockExpired):
			fmt.Fprintf(&transcript, "gave up after %s waiting for another environment's setup of %s to finish; none of its setup statements ran\n", checkoutSetupLockWait, rel)
			finish(transcript.String(), false)
			continue
		default:
			fmt.Fprintln(&transcript, err)
			finish(transcript.String(), false)
			continue
		}
		code := projectcli.RunManifest(d, m, projectcli.VerbSetup, nil)
		release()
		finish(transcript.String(), code == 0)
	}

	// Step n+1..: each setup: command via a shell in the launch cwd as the unprivileged user.
	if len(cfg.Env.Setup) > 0 {
		cwd := cfg.LaunchCwd()
		missingCwd := cwdMissing(cwd)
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

// projectSetupDeps wires one walked checkout's `kc project setup`: the production per-repo manifest
// source and repo root, the advisory sequence's OWN injected runner (so the walk is faked in tests
// exactly as every other step is), the HOME-pinned environment the `setup:` lines run under, and one
// buffer for the whole run — the transcript becomes that step's output tail and its pod-log relay.
func projectSetupDeps(root string, runner wexec.Runner, env []string, transcript io.Writer) projectcli.Deps {
	d := projectcli.NewDepsForRepo(root, transcript, transcript)
	d.Runner = runner
	d.Env = env
	return d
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

// Package setupstate is the setup state machine that gates /readyz (D033, worker.md R2).
//
// Setup runs once at pod startup, in order, in a background goroutine (the steps shell out
// to git/tmux/the VS Code CLI). /readyz reports per-step progress and is 200 only after
// every applicable step is done. A failed step stops the run and leaves the worker
// not-ready (503) — so the pod never becomes Ready, which is the correct signal.
//
// Post-D045 the worker does NOT clone (the controller does); the gating steps are github-auth →
// render-claude-md → launch-claude → (optional) start-tunnel. The apt+setup-command sequence is
// advisory (setupstatus, slice 005) and does not run through this gating machine.
package setupstate

import (
	"fmt"
	"log/slog"
	"sync"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// Setup phase slugs reported on /readyz and /status.
const (
	PhaseSettingUp = "setting-up"
	PhaseReady     = "ready"
	PhaseError     = "error"
)

// Step is one ordered setup step. A disabled step is reported as skipped.
type Step struct {
	Name    string
	Run     func() error
	Enabled bool
}

// SetupState is a thread-safe view of setup progress, snapshotted by /readyz and /status.
type SetupState struct {
	mu    sync.Mutex
	steps map[string]contracts.ReadyStep
	order []string
	phase string
	ready bool
}

// New builds a SetupState seeded with the ordered step names, all pending.
func New(stepNames []string) *SetupState {
	steps := make(map[string]contracts.ReadyStep, len(stepNames))
	order := make([]string, 0, len(stepNames))
	for _, name := range stepNames {
		steps[name] = contracts.ReadyStep{Name: name, Status: contracts.StepStatusPending}
		order = append(order, name)
	}
	return &SetupState{
		steps: steps,
		order: order,
		phase: PhaseSettingUp,
	}
}

func (s *SetupState) set(name string, status contracts.StepStatus, errMsg *string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.steps[name] = contracts.ReadyStep{Name: name, Status: status, Error: errMsg}
}

func (s *SetupState) start(name string) { s.set(name, contracts.StepStatusInProgress, nil) }
func (s *SetupState) done(name string)  { s.set(name, contracts.StepStatusDone, nil) }
func (s *SetupState) skip(name string)  { s.set(name, contracts.StepStatusSkipped, nil) }

func (s *SetupState) fail(name, errMsg string) {
	s.set(name, contracts.StepStatusFailed, &errMsg)
	s.mu.Lock()
	defer s.mu.Unlock()
	s.phase = PhaseError
}

func (s *SetupState) complete() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.phase = PhaseReady
	s.ready = true
}

// Snapshot returns a consistent copy of the current report under the lock.
func (s *SetupState) Snapshot() contracts.ReadyzReport {
	s.mu.Lock()
	defer s.mu.Unlock()
	steps := make([]contracts.ReadyStep, 0, len(s.order))
	for _, name := range s.order {
		steps = append(steps, s.steps[name])
	}
	return contracts.ReadyzReport{
		Ready: s.ready,
		Phase: s.phase,
		Steps: steps,
	}
}

// RunSetup executes the steps in order, updating state. It stops on the first failure,
// capturing the error message, leaving readiness false.
func RunSetup(steps []Step, state *SetupState) {
	for _, step := range steps {
		if !step.Enabled {
			state.skip(step.Name)
			continue
		}
		state.start(step.Name)
		if err := step.Run(); err != nil {
			slog.Error("setup step failed", "step", step.Name, "error", err)
			state.fail(step.Name, fmt.Sprintf("%v", err))
			return
		}
		state.done(step.Name)
	}
	state.complete()
}

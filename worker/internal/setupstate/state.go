// Package setupstate is the setup state machine that gates /readyz (D033, worker.md R2).
//
// Setup runs once at pod startup, in order, in a background goroutine (the steps shell out
// to git/tmux/the VS Code CLI). /readyz reports per-step progress and is 200 only after
// every applicable step is done. A failed step stops the run and leaves the worker
// not-ready (503) — so the pod never becomes Ready, which is the correct signal.
//
// Post-D045 the worker does NOT clone (the controller does); the gating steps are github-auth →
// render-claude-md → launch-claude → (optional) start-tunnel. The advisory setup sequence is
// advisory (setupstatus, slice 005) and does not run through this gating machine.
package setupstate

import (
	"fmt"
	"log/slog"
	"sync"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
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
	// settled holds one channel per step, closed once that step can no longer change (Settled).
	settled map[string]chan struct{}
	// statusSignal is the worker-status freshness poke (status-changed) fired from each of the three
	// state-writers below — the gating-machine half of the whole-/status signal (D126). The machine's
	// phase is served on /status, so coupling the poke to its writers means every step transition and
	// the setting-up → ready flip pokes the controller without a separate call at each site. Each writer
	// fires it AFTER its write and under s.mu, so a re-reading controller always observes the
	// just-written state (WK-08); that is safe because the injected closure (hub.Forward) takes only the
	// hub's own lock and never re-enters the state. It defaults to a no-op so New's signature stays
	// stable and the machine runs unwired (in tests, and before main.go wires it); production wires the
	// shared closure via SetStatusSignal, in-package tests set it directly.
	statusSignal func()
}

// New builds a SetupState seeded with the ordered step names, all pending.
func New(stepNames []string) *SetupState {
	steps := make(map[string]contracts.ReadyStep, len(stepNames))
	order := make([]string, 0, len(stepNames))
	settled := make(map[string]chan struct{}, len(stepNames))
	for _, name := range stepNames {
		steps[name] = contracts.ReadyStep{Name: name, Status: contracts.StepStatusPending}
		order = append(order, name)
		settled[name] = make(chan struct{})
	}
	return &SetupState{
		steps:        steps,
		order:        order,
		phase:        PhaseSettingUp,
		settled:      settled,
		statusSignal: func() {},
	}
}

// SetStatusSignal wires the shared status-changed freshness closure (called once from main.go, after
// New and before RunSetup starts). New's signature stays stable; this is the production-only setter
// (in-package tests set the field directly).
func (s *SetupState) SetStatusSignal(signal func()) {
	s.statusSignal = signal
}

// setStepLocked records one step's status. The caller holds s.mu and fires the poke.
func (s *SetupState) setStepLocked(name string, status contracts.StepStatus, errMsg *string) {
	s.steps[name] = contracts.ReadyStep{Name: name, Status: status, Error: errMsg}
}

func (s *SetupState) set(name string, status contracts.StepStatus, errMsg *string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.setStepLocked(name, status, errMsg)
	s.statusSignal()
}

func (s *SetupState) start(name string) { s.set(name, contracts.StepStatusInProgress, nil) }
func (s *SetupState) done(name string)  { s.finish(name, contracts.StepStatusDone) }
func (s *SetupState) skip(name string)  { s.finish(name, contracts.StepStatusSkipped) }

// finish records a step's terminal status and settles it in one locked section, with one poke.
func (s *SetupState) finish(name string, status contracts.StepStatus) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.setStepLocked(name, status, nil)
	close(s.settled[name])
	s.statusSignal()
}

// fail records the failed step AND the phase flip in ONE locked section, so a reader never observes a
// failed step under a still-setting-up phase and the pair produces exactly one poke. RunSetup stops at
// the failure, so the failed step and every step still pending after it settle here too.
func (s *SetupState) fail(name, errMsg string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.setStepLocked(name, contracts.StepStatusFailed, &errMsg)
	s.phase = PhaseError
	for _, n := range s.order {
		if st := s.steps[n].Status; st != contracts.StepStatusDone && st != contracts.StepStatusSkipped {
			close(s.settled[n])
		}
	}
	s.statusSignal()
}

// Settled returns a channel closed once the named step can no longer change: it is done, skipped or
// failed, or an earlier step failed and stopped the run before it. Only RunSetup's transitions close
// it.
func (s *SetupState) Settled(name string) <-chan struct{} {
	return s.settled[name]
}

func (s *SetupState) complete() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.phase = PhaseReady
	s.ready = true
	s.statusSignal()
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

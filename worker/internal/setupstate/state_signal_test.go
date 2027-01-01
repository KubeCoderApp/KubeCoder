package setupstate

import (
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/notify"
)

// fireObservation is the machine's private state as the poke fires. It is read WITHOUT Snapshot():
// the signal runs inside the writer's critical section and s.mu is not reentrant, so going through
// the public reader would deadlock.
type fireObservation struct {
	phase string
	ready bool
	steps map[string]contracts.ReadyStep
}

// recordFires wires an in-package signal capturing the state at every fire. The writers all run on
// the caller's goroutine, so the append needs no lock of its own.
func recordFires(s *SetupState) *[]fireObservation {
	var fires []fireObservation
	s.statusSignal = func() {
		steps := make(map[string]contracts.ReadyStep, len(s.steps))
		for name, step := range s.steps {
			steps[name] = step
		}
		fires = append(fires, fireObservation{phase: s.phase, ready: s.ready, steps: steps})
	}
	return &fires
}

// A clean run pokes once per observable change, ending with the setting-up → ready flip — the
// transition D126 names — with the new phase already readable at fire time (WK-08).
func TestSuccessfulRunFiresPerTransitionAndOnComplete(t *testing.T) {
	state := New([]string{"a", "b"})
	fires := recordFires(state)

	RunSetup([]Step{
		{Name: "a", Run: noop, Enabled: true},
		{Name: "b", Run: noop, Enabled: true},
	}, state)

	want := []struct {
		phase  string
		ready  bool
		step   string
		status contracts.StepStatus
	}{
		{PhaseSettingUp, false, "a", contracts.StepStatusInProgress},
		{PhaseSettingUp, false, "a", contracts.StepStatusDone},
		{PhaseSettingUp, false, "b", contracts.StepStatusInProgress},
		{PhaseSettingUp, false, "b", contracts.StepStatusDone},
		{PhaseReady, true, "b", contracts.StepStatusDone},
	}
	if len(*fires) != len(want) {
		t.Fatalf("fires = %d, want %d (start+done per step, then complete)", len(*fires), len(want))
	}
	for i, w := range want {
		got := (*fires)[i]
		if got.phase != w.phase || got.ready != w.ready || got.steps[w.step].Status != w.status {
			t.Errorf("fire %d = {phase %q, ready %v, %s %q}, want {phase %q, ready %v, %s %q}",
				i, got.phase, got.ready, w.step, got.steps[w.step].Status,
				w.phase, w.ready, w.step, w.status)
		}
	}
}

// A disabled step is a state change too, so its skip pokes.
func TestSkippedStepFires(t *testing.T) {
	state := New([]string{"a", "b"})
	fires := recordFires(state)

	RunSetup([]Step{
		{Name: "a", Run: noop, Enabled: true},
		{Name: "b", Run: noop, Enabled: false},
	}, state)

	if len(*fires) != 4 {
		t.Fatalf("fires = %d, want 4 (start a, done a, skip b, complete)", len(*fires))
	}
	if got := (*fires)[2].steps["b"].Status; got != contracts.StepStatusSkipped {
		t.Errorf("b status at the skip fire = %q, want skipped", got)
	}
}

// The failure path is the subtlety: it writes both the step and the phase, and must poke exactly
// once, with BOTH writes already observable (WK-08) — never midway, leaving the phase stale.
func TestFailureFiresOnceWithPhaseErrorAlreadyObservable(t *testing.T) {
	state := New([]string{"a", "b", "c"})
	fires := recordFires(state)

	RunSetup([]Step{
		{Name: "a", Run: noop, Enabled: true},
		{Name: "b", Run: func() error { return errors.New("nope") }, Enabled: true},
		{Name: "c", Run: noop, Enabled: true},
	}, state)

	if len(*fires) != 4 {
		t.Fatalf("fires = %d, want 4 (start a, done a, start b, then ONE fire for the failure)", len(*fires))
	}
	last := (*fires)[3]
	if last.phase != PhaseError {
		t.Errorf("phase at the failure fire = %q, want %q already set (WK-08)", last.phase, PhaseError)
	}
	if last.ready {
		t.Errorf("ready at the failure fire = true, want false")
	}
	if last.steps["b"].Status != contracts.StepStatusFailed {
		t.Errorf("b status at the failure fire = %q, want failed", last.steps["b"].Status)
	}
	if last.steps["b"].Error == nil || !strings.Contains(*last.steps["b"].Error, "nope") {
		t.Errorf("b error at the failure fire = %v, want to contain 'nope'", last.steps["b"].Error)
	}
	if last.steps["c"].Status != contracts.StepStatusPending {
		t.Errorf("c status at the failure fire = %q, want pending", last.steps["c"].Status)
	}
}

// A state with no SetStatusSignal call defaults the fire to a no-op, so the run does not panic.
func TestRunWithoutSetStatusSignalDoesNotPanic(t *testing.T) {
	state := New([]string{"a"})

	RunSetup([]Step{{Name: "a", Run: noop, Enabled: true}}, state)

	if !state.Snapshot().Ready {
		t.Errorf("ready = false, want true")
	}
}

// A real notify.New() status-changed closure with NO subscriber lets the run finish promptly — the
// poke is dropped best-effort and never blocks a writer holding s.mu.
func TestRunSetupBestEffortWithNoSubscriber(t *testing.T) {
	hub := notify.New()
	if hub.SubscriberCount() != 0 {
		t.Fatalf("expected no subscriber, got %d", hub.SubscriberCount())
	}
	state := New([]string{"a"})
	state.SetStatusSignal(func() {
		hub.Forward(contracts.AgentNotificationForward{EnvId: "env-x", Kind: contracts.NotificationKindStatusChanged})
	})

	done := make(chan struct{})
	go func() {
		RunSetup([]Step{{Name: "a", Run: noop, Enabled: true}}, state)
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("RunSetup blocked firing status-changed with no subscriber (best-effort violated)")
	}
}

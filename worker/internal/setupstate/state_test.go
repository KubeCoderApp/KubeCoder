package setupstate

import (
	"errors"
	"strings"
	"sync"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

func noop() error { return nil }

func statuses(report contracts.ReadyzReport) []string {
	out := make([]string, 0, len(report.Steps))
	for _, s := range report.Steps {
		out = append(out, string(s.Status))
	}
	return out
}

func TestAllDoneIsReady(t *testing.T) {
	state := New([]string{"a", "b"})
	RunSetup([]Step{
		{Name: "a", Run: noop, Enabled: true},
		{Name: "b", Run: noop, Enabled: true},
	}, state)
	report := state.Snapshot()
	if !report.Ready {
		t.Errorf("ready = false, want true")
	}
	if report.Phase != PhaseReady {
		t.Errorf("phase = %q, want %q", report.Phase, PhaseReady)
	}
	if got := statuses(report); got[0] != "done" || got[1] != "done" {
		t.Errorf("statuses = %v, want [done done]", got)
	}
}

func TestDisabledStepIsSkipped(t *testing.T) {
	state := New([]string{"a", "b"})
	RunSetup([]Step{
		{Name: "a", Run: noop, Enabled: true},
		{Name: "b", Run: noop, Enabled: false},
	}, state)
	report := state.Snapshot()
	if !report.Ready {
		t.Errorf("ready = false, want true")
	}
	if got := statuses(report); got[0] != "done" || got[1] != "skipped" {
		t.Errorf("statuses = %v, want [done skipped]", got)
	}
}

func TestFailureStopsRunAndBlocksReadiness(t *testing.T) {
	state := New([]string{"a", "b", "c"})
	RunSetup([]Step{
		{Name: "a", Run: noop, Enabled: true},
		{Name: "b", Run: func() error { return errors.New("nope") }, Enabled: true},
		{Name: "c", Run: noop, Enabled: true},
	}, state)
	report := state.Snapshot()
	if report.Ready {
		t.Errorf("ready = true, want false")
	}
	if report.Phase != PhaseError {
		t.Errorf("phase = %q, want %q", report.Phase, PhaseError)
	}
	byName := map[string]contracts.ReadyStep{}
	for _, s := range report.Steps {
		byName[s.Name] = s
	}
	if byName["a"].Status != "done" {
		t.Errorf("a status = %q, want done", byName["a"].Status)
	}
	if byName["b"].Status != "failed" {
		t.Errorf("b status = %q, want failed", byName["b"].Status)
	}
	if byName["c"].Status != "pending" {
		t.Errorf("c status = %q, want pending", byName["c"].Status)
	}
	if byName["b"].Error == nil || !strings.Contains(*byName["b"].Error, "nope") {
		t.Errorf("b error = %v, want to contain 'nope'", byName["b"].Error)
	}
}

func TestConcurrentSnapshotNoRace(t *testing.T) {
	state := New([]string{"a", "b", "c"})
	var wg sync.WaitGroup
	// One goroutine snapshots repeatedly while another runs the setup.
	wg.Add(1)
	go func() {
		defer wg.Done()
		for i := 0; i < 1000; i++ {
			_ = state.Snapshot()
		}
	}()
	RunSetup([]Step{
		{Name: "a", Run: noop, Enabled: true},
		{Name: "b", Run: noop, Enabled: true},
		{Name: "c", Run: noop, Enabled: true},
	}, state)
	wg.Wait()
	if !state.Snapshot().Ready {
		t.Errorf("expected ready after run")
	}
}

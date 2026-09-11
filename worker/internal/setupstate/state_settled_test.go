package setupstate

import (
	"errors"
	"testing"
)

func isClosed(ch <-chan struct{}) bool {
	select {
	case <-ch:
		return true
	default:
		return false
	}
}

// A step settles when it finishes — done or skipped — and not before: pending and in-progress steps
// can still change.
func TestSettledClosesWhenTheStepFinishes(t *testing.T) {
	state := New([]string{"a", "b", "c"})
	for _, name := range []string{"a", "b", "c"} {
		if isClosed(state.Settled(name)) {
			t.Fatalf("%s settled before the run started", name)
		}
	}

	running := make(chan struct{})
	release := make(chan struct{})
	finished := make(chan struct{})
	go func() {
		defer close(finished)
		RunSetup([]Step{
			{Name: "a", Run: func() error { close(running); <-release; return nil }, Enabled: true},
			{Name: "b", Enabled: false},
			{Name: "c", Run: noop, Enabled: true},
		}, state)
	}()

	<-running
	if isClosed(state.Settled("a")) {
		t.Error("a settled while in progress")
	}
	close(release)
	<-finished
	for _, name := range []string{"a", "b", "c"} {
		if !isClosed(state.Settled(name)) {
			t.Errorf("%s not settled after the run finished", name)
		}
	}
}

// A failure stops the run, so the failed step settles and so does every step after it that will now
// never run — a waiter on a later step is not stranded by a chain that has stopped.
func TestSettledClosesEveryStepAFailureStops(t *testing.T) {
	state := New([]string{"a", "b", "c"})
	RunSetup([]Step{
		{Name: "a", Run: noop, Enabled: true},
		{Name: "b", Run: func() error { return errors.New("nope") }, Enabled: true},
		{Name: "c", Run: noop, Enabled: true},
	}, state)

	for _, name := range []string{"a", "b", "c"} {
		if !isClosed(state.Settled(name)) {
			t.Errorf("%s not settled after the run stopped at b", name)
		}
	}
	if got := statuses(state.Snapshot()); got[2] != "pending" {
		t.Errorf("c status = %q, want pending (settled without running)", got[2])
	}
}

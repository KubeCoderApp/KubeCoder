package setupprogress

import (
	"sync"
	"testing"
	"time"
)

// waitForPhase blocks briefly for a phase on ch, failing the test if none arrives.
func waitForPhase(t *testing.T, ch chan Phase) Phase {
	t.Helper()
	select {
	case p := <-ch:
		return p
	case <-time.After(2 * time.Second):
		t.Fatal("no phase received within deadline")
		return ""
	}
}

// TS-155-01: a fresh hub is running — the sequence has not been reported over.
func TestNewHubIsRunning(t *testing.T) {
	if got := New().Phase(); got != PhaseRunning {
		t.Errorf("phase of a fresh hub = %q, want running", got)
	}
}

// TS-155-02: a subscriber connected BEFORE the transition is told running at subscribe time and
// receives the transition on its channel.
func TestSubscriberBeforeTransitionReceivesIt(t *testing.T) {
	h := New()
	phase, sub := h.Subscribe()
	defer h.Unsubscribe(sub)
	if phase != PhaseRunning {
		t.Fatalf("phase at subscribe = %q, want running", phase)
	}

	h.FinalStatusServed()

	if got := waitForPhase(t, sub); got != PhaseFinished {
		t.Errorf("phase on the channel = %q, want finished", got)
	}
}

// TS-155-03 (V21): a client that connects AFTER the transition still learns it — Subscribe hands
// back the current level, so the fact is not lost to whoever was not listening when it happened.
// Nothing further arrives on its channel: the level was already delivered.
func TestLateSubscriberLearnsFinished(t *testing.T) {
	h := New()
	h.FinalStatusServed()

	phase, sub := h.Subscribe()
	defer h.Unsubscribe(sub)
	if phase != PhaseFinished {
		t.Fatalf("phase at a late subscribe = %q, want finished", phase)
	}
	select {
	case p := <-sub:
		t.Errorf("late subscriber also received %q on its channel, want nothing (the level was returned)", p)
	case <-time.After(50 * time.Millisecond):
	}
}

// TS-155-04: the transition is announced exactly once — a second (and third) FinalStatusServed is a
// no-op, so a controller pulling /status repeatedly does not re-announce.
func TestFinalStatusServedIsIdempotent(t *testing.T) {
	h := New()
	_, sub := h.Subscribe()
	defer h.Unsubscribe(sub)

	h.FinalStatusServed()
	h.FinalStatusServed()
	h.FinalStatusServed()

	if got := waitForPhase(t, sub); got != PhaseFinished {
		t.Fatalf("first value = %q, want finished", got)
	}
	select {
	case p := <-sub:
		t.Errorf("second value %q on the channel, want the transition announced once", p)
	case <-time.After(50 * time.Millisecond):
	}
	if got := h.Phase(); got != PhaseFinished {
		t.Errorf("phase = %q, want finished", got)
	}
}

// TS-155-05: every connected subscriber gets the transition, and an unsubscribed one gets nothing
// (the registry is the fan-out set).
func TestBroadcastReachesEverySubscriber(t *testing.T) {
	h := New()
	_, a := h.Subscribe()
	defer h.Unsubscribe(a)
	_, b := h.Subscribe()
	defer h.Unsubscribe(b)
	_, gone := h.Subscribe()
	h.Unsubscribe(gone)
	if h.SubscriberCount() != 2 {
		t.Fatalf("subscribers = %d, want 2", h.SubscriberCount())
	}

	h.FinalStatusServed()

	if got := waitForPhase(t, a); got != PhaseFinished {
		t.Errorf("subscriber a = %q, want finished", got)
	}
	if got := waitForPhase(t, b); got != PhaseFinished {
		t.Errorf("subscriber b = %q, want finished", got)
	}
	select {
	case p := <-gone:
		t.Errorf("unsubscribed channel received %q, want nothing", p)
	default:
	}
}

// TS-155-06: Unsubscribe is idempotent — unsubscribing twice (the SSE handler's defer after an
// early return) is a no-op.
func TestUnsubscribeIsIdempotent(t *testing.T) {
	h := New()
	_, sub := h.Subscribe()
	h.Unsubscribe(sub)
	h.Unsubscribe(sub)
	if h.SubscriberCount() != 0 {
		t.Errorf("subscribers = %d, want 0", h.SubscriberCount())
	}
}

// TS-155-07: Shutdown closes the broadcast channel and is idempotent (a second call must not panic
// on a double close).
func TestShutdownBroadcastsOnceAndIsIdempotent(t *testing.T) {
	h := New()
	select {
	case <-h.ShutdownC():
		t.Fatal("ShutdownC receives before Shutdown")
	default:
	}

	h.Shutdown()
	h.Shutdown()

	select {
	case <-h.ShutdownC():
	case <-time.After(2 * time.Second):
		t.Fatal("ShutdownC did not receive after Shutdown")
	}
}

// TS-155-08: Subscribe / Unsubscribe / FinalStatusServed / Phase are safe concurrently (the -race
// assertion), and the level still reads finished afterwards.
func TestConcurrentSubscribeAndServeNoRace(t *testing.T) {
	h := New()
	var wg sync.WaitGroup

	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 100; j++ {
				_, sub := h.Subscribe()
				_ = h.Phase()
				h.Unsubscribe(sub)
			}
		}()
	}
	wg.Add(1)
	go func() {
		defer wg.Done()
		for j := 0; j < 100; j++ {
			h.FinalStatusServed()
		}
	}()

	wg.Wait()
	if got := h.Phase(); got != PhaseFinished {
		t.Errorf("phase = %q, want finished", got)
	}
}

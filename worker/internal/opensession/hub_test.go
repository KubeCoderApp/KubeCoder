package opensession

import (
	"sync"
	"testing"
	"time"
)

func sampleSignal() Signal {
	return Signal{Name: "claude", Cwd: "/work/proj"}
}

// TS-01-01: Forward with no subscribers is a no-op drop (no panic, no block).
func TestOpenHubForwardNoSubscriberDrops(t *testing.T) {
	h := New()
	done := make(chan struct{})
	go func() {
		h.Forward(sampleSignal())
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("Forward blocked with no subscriber")
	}
	if h.SubscriberCount() != 0 {
		t.Errorf("SubscriberCount = %d, want 0", h.SubscriberCount())
	}
}

// TS-01-02: Forward with one subscriber delivers exactly the signal to it.
func TestOpenHubForwardOneSubscriberDelivers(t *testing.T) {
	h := New()
	sub := h.Subscribe("")
	defer h.Unsubscribe(sub)
	if h.SubscriberCount() != 1 {
		t.Fatalf("SubscriberCount = %d, want 1", h.SubscriberCount())
	}

	s := sampleSignal()
	h.Forward(s)

	select {
	case got := <-sub:
		if got.Name != s.Name || got.Cwd != s.Cwd {
			t.Errorf("subscriber got %+v, want %+v", got, s)
		}
	case <-time.After(time.Second):
		t.Fatal("subscriber received nothing")
	}
}

// TS-01-03: Forward with two subscribers fans out to both.
func TestOpenHubForwardFanOut(t *testing.T) {
	h := New()
	a := h.Subscribe("")
	b := h.Subscribe("")
	defer h.Unsubscribe(a)
	defer h.Unsubscribe(b)

	s := sampleSignal()
	h.Forward(s)

	for i, ch := range []chan Signal{a, b} {
		select {
		case got := <-ch:
			if got.Name != s.Name || got.Cwd != s.Cwd {
				t.Errorf("subscriber %d got %+v, want %+v", i, got, s)
			}
		case <-time.After(time.Second):
			t.Fatalf("subscriber %d received nothing", i)
		}
	}
}

// TS-01-04: a forward after unsubscribe is not delivered to the former subscriber; a remaining
// subscriber still receives, and SubscriberCount drops.
func TestOpenHubForwardAfterUnsubscribe(t *testing.T) {
	h := New()
	gone := h.Subscribe("")
	stay := h.Subscribe("")
	defer h.Unsubscribe(stay)

	h.Unsubscribe(gone)
	if h.SubscriberCount() != 1 {
		t.Fatalf("SubscriberCount = %d, want 1 after unsubscribe", h.SubscriberCount())
	}

	h.Forward(sampleSignal())

	select {
	case <-stay:
	case <-time.After(time.Second):
		t.Fatal("remaining subscriber received nothing")
	}
	select {
	case got, ok := <-gone:
		if ok {
			t.Errorf("former subscriber received %+v after unsubscribe, want nothing", got)
		}
	default:
		// nothing buffered on the unsubscribed channel — correct.
	}
}

// TS-03-01 (WK-01): Shutdown closes ShutdownC (receivable), is idempotent (a second call does not
// panic, sync.Once), and does not disturb Forward/SubscriberCount.
func TestOpenHubShutdownBroadcastIdempotent(t *testing.T) {
	h := New()

	select {
	case <-h.ShutdownC():
		t.Fatal("ShutdownC receivable before Shutdown")
	default:
	}

	h.Shutdown()
	select {
	case <-h.ShutdownC():
	case <-time.After(time.Second):
		t.Fatal("ShutdownC not receivable after Shutdown")
	}

	// Idempotent: a second Shutdown must not panic on a double close.
	h.Shutdown()

	sub := h.Subscribe("")
	defer h.Unsubscribe(sub)
	if h.SubscriberCount() != 1 {
		t.Fatalf("SubscriberCount = %d, want 1", h.SubscriberCount())
	}
	h.Forward(sampleSignal())
	select {
	case <-sub:
	case <-time.After(time.Second):
		t.Fatal("subscriber received nothing after Shutdown")
	}
}

// TS-01-05: concurrent Subscribe/Unsubscribe/Forward is race-clean (run under -race).
func TestOpenHubConcurrentRaceClean(t *testing.T) {
	h := New()
	var wg sync.WaitGroup

	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 100; j++ {
				h.Forward(sampleSignal())
			}
		}()
	}
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 100; j++ {
				ch := h.Subscribe("")
				go func() {
					for range ch {
					}
				}()
				h.Unsubscribe(ch)
				close(ch)
			}
		}()
	}
	wg.Wait()
}

package notify

import (
	"sync"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

func sampleForward() contracts.AgentNotificationForward {
	msg := "hi"
	return contracts.AgentNotificationForward{
		EnvId:   "ns-proj-abc123",
		Kind:    contracts.NotificationKindNotification,
		Message: &msg,
	}
}

// TS-04-01: Forward with no subscribers is a no-op drop (no panic, no block).
func TestForwardNoSubscriberDrops(t *testing.T) {
	h := New()
	done := make(chan struct{})
	go func() {
		h.Forward(sampleForward())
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

// TS-04-02: Forward with one subscriber delivers exactly f to it.
func TestForwardOneSubscriberDelivers(t *testing.T) {
	h := New()
	sub := h.Subscribe()
	defer h.Unsubscribe(sub)
	if h.SubscriberCount() != 1 {
		t.Fatalf("SubscriberCount = %d, want 1", h.SubscriberCount())
	}

	f := sampleForward()
	h.Forward(f)

	select {
	case got := <-sub:
		if got.EnvId != f.EnvId || got.Kind != f.Kind || got.Message == nil || *got.Message != *f.Message {
			t.Errorf("subscriber got %+v, want %+v", got, f)
		}
	case <-time.After(time.Second):
		t.Fatal("subscriber received nothing")
	}
}

// TS-04-03: Forward with two subscribers fans out to both.
func TestForwardFanOut(t *testing.T) {
	h := New()
	a := h.Subscribe()
	b := h.Subscribe()
	defer h.Unsubscribe(a)
	defer h.Unsubscribe(b)

	f := sampleForward()
	h.Forward(f)

	for i, ch := range []chan contracts.AgentNotificationForward{a, b} {
		select {
		case got := <-ch:
			if got.Kind != f.Kind {
				t.Errorf("subscriber %d got kind %q, want %q", i, got.Kind, f.Kind)
			}
		case <-time.After(time.Second):
			t.Fatalf("subscriber %d received nothing", i)
		}
	}
}

// TS-04-04: a forward after unsubscribe is not delivered to the former subscriber; a remaining
// subscriber still receives.
func TestForwardAfterUnsubscribe(t *testing.T) {
	h := New()
	gone := h.Subscribe()
	stay := h.Subscribe()
	defer h.Unsubscribe(stay)

	h.Unsubscribe(gone)
	if h.SubscriberCount() != 1 {
		t.Fatalf("SubscriberCount = %d, want 1 after unsubscribe", h.SubscriberCount())
	}

	h.Forward(sampleForward())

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
func TestHubShutdownBroadcastIdempotent(t *testing.T) {
	h := New()

	// Before Shutdown, ShutdownC is open — a non-blocking receive finds nothing.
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

	// Forward/SubscriberCount still behave after Shutdown — a subscriber still receives a forward.
	sub := h.Subscribe()
	defer h.Unsubscribe(sub)
	if h.SubscriberCount() != 1 {
		t.Fatalf("SubscriberCount = %d, want 1", h.SubscriberCount())
	}
	h.Forward(sampleForward())
	select {
	case <-sub:
	case <-time.After(time.Second):
		t.Fatal("subscriber received nothing after Shutdown")
	}
}

// TS-04-05: concurrent Subscribe/Unsubscribe/Forward is race-clean (run under -race).
func TestHubConcurrentRaceClean(t *testing.T) {
	h := New()
	var wg sync.WaitGroup

	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 100; j++ {
				h.Forward(sampleForward())
			}
		}()
	}
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 100; j++ {
				ch := h.Subscribe()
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

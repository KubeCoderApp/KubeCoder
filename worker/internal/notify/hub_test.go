package notify

import (
	"sync"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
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

// fill enqueues into ch until its buffer is full, so the next Forward must drop for it. It sends
// zero values directly rather than through the hub, leaving the hub's own bookkeeping untouched.
func fill(t *testing.T, ch chan contracts.AgentNotificationForward) {
	t.Helper()
	for {
		select {
		case ch <- contracts.AgentNotificationForward{}:
		default:
			return
		}
	}
}

// V02: Forward returns the number of subscribers that enqueued the value — zero with none
// connected, and one per subscriber that took it.
func TestForwardReturnsEnqueuedCount(t *testing.T) {
	h := New()
	if n := h.Forward(sampleForward()); n != 0 {
		t.Errorf("Forward with no subscriber = %d, want 0", n)
	}

	a := h.Subscribe()
	defer h.Unsubscribe(a)
	if n := h.Forward(sampleForward()); n != 1 {
		t.Errorf("Forward with one subscriber = %d, want 1", n)
	}

	b := h.Subscribe()
	defer h.Unsubscribe(b)
	if n := h.Forward(sampleForward()); n != 2 {
		t.Errorf("Forward with two subscribers = %d, want 2", n)
	}
}

// V01/V05: a connected subscriber whose buffer is full takes nothing, so Forward returns 0 even
// though SubscriberCount is 1 — the drop route that used to read as a delivery. Delivery itself is
// unchanged: the send stays non-blocking, so Forward still returns promptly.
func TestForwardFullSubscriberCountsZero(t *testing.T) {
	h := New()
	sub := h.Subscribe()
	defer h.Unsubscribe(sub)
	fill(t, sub)

	done := make(chan int, 1)
	go func() { done <- h.Forward(sampleForward()) }()
	select {
	case n := <-done:
		if n != 0 {
			t.Errorf("Forward into a full subscriber = %d, want 0", n)
		}
	case <-time.After(time.Second):
		t.Fatal("Forward blocked on a full subscriber")
	}
	if h.SubscriberCount() != 1 {
		t.Errorf("SubscriberCount = %d, want 1 — the subscriber is connected, it just took nothing", h.SubscriberCount())
	}
}

// V01: a mixed fan-out counts only the takers — one full subscriber and one with room yields 1, and
// the one with room receives the value.
func TestForwardMixedFanOutCountsTakers(t *testing.T) {
	h := New()
	full := h.Subscribe()
	open := h.Subscribe()
	defer h.Unsubscribe(full)
	defer h.Unsubscribe(open)
	fill(t, full)

	f := sampleForward()
	if n := h.Forward(f); n != 1 {
		t.Errorf("Forward across one full and one open subscriber = %d, want 1", n)
	}
	select {
	case got := <-open:
		if got.Kind != f.Kind {
			t.Errorf("open subscriber got kind %q, want %q", got.Kind, f.Kind)
		}
	case <-time.After(time.Second):
		t.Fatal("the subscriber with room received nothing")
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

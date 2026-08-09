// Package notify is the worker's in-process notification hub: the single forwarder shared
// between the MCP tool handlers (producers) and the SSE notification endpoint (consumer /
// subscriber registry). The worker stays a pure server (D002) — a tool call produces a
// forward, the controller subscribes on the SSE endpoint and consumes it; the hub itself
// decides nothing.
//
// Delivery is best-effort with no buffering or replay (slice 004): Forward fans a value out
// to every currently-connected subscriber and drops it when none is connected (or when a
// subscriber's channel is full). It reports how many subscribers took the value, which is how
// a producer answers honestly for a drop it cannot prevent. The registry is mutex-guarded so
// Subscribe/Unsubscribe (from SSE handler goroutines) and Forward (from MCP tool-handler
// goroutines) are safe concurrently.
package notify

import (
	"sync"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// subscriberBuffer is the per-subscriber channel buffer. A small buffer absorbs a momentary
// reader stall without blocking a producer; a full channel drops the forward (best-effort).
const subscriberBuffer = 8

// Hub is the shared, best-effort notification forwarder. The zero value is not usable; build
// one with New.
type Hub struct {
	mu          sync.Mutex
	subscribers map[chan contracts.AgentNotificationForward]struct{}

	// shutdown is the worker-shutdown broadcast the SSE handler selects on: closing it ends every
	// parked /notifications handler promptly (http.Server.Shutdown does NOT cancel in-flight request
	// contexts, so the long-lived stream needs its own drain signal). once makes the close idempotent.
	shutdown chan struct{}
	once     sync.Once
}

// New builds an empty Hub with no subscribers.
func New() *Hub {
	return &Hub{
		subscribers: map[chan contracts.AgentNotificationForward]struct{}{},
		shutdown:    make(chan struct{}),
	}
}

// Subscribe registers a new subscriber and returns its buffered channel. The SSE handler reads
// from this channel and MUST call Unsubscribe (with the same channel) when the client
// disconnects so the registry does not leak.
func (h *Hub) Subscribe() chan contracts.AgentNotificationForward {
	ch := make(chan contracts.AgentNotificationForward, subscriberBuffer)
	h.mu.Lock()
	h.subscribers[ch] = struct{}{}
	h.mu.Unlock()
	return ch
}

// Unsubscribe removes a subscriber registered by Subscribe. It is idempotent — unsubscribing a
// channel that is not (or no longer) registered is a no-op.
func (h *Hub) Unsubscribe(ch chan contracts.AgentNotificationForward) {
	h.mu.Lock()
	delete(h.subscribers, ch)
	h.mu.Unlock()
}

// Forward fans f out to every currently-connected subscriber with a non-blocking send and returns
// how many of them enqueued it. With no subscriber (or a full subscriber channel) the forward is
// dropped — there is no buffering or replay, and Forward never blocks a producer (a tool call) on
// a slow/absent consumer — so a zero return means the value reached nobody, whichever way it was
// dropped. Because the count comes out of the fan-out itself it cannot disagree with what actually
// happened, the way a separate SubscriberCount read taken before or after can.
func (h *Hub) Forward(f contracts.AgentNotificationForward) int {
	h.mu.Lock()
	defer h.mu.Unlock()
	n := 0
	for ch := range h.subscribers {
		select {
		case ch <- f:
			n++
		default:
			// Best-effort: a full subscriber channel drops this forward rather than blocking.
		}
	}
	return n
}

// SubscriberCount reports the number of currently-connected subscribers (for logging / the
// LV-01 "feature works" signal). It is an OBSERVABILITY read only: a connected subscriber is not
// proof its buffer had room, so deliverability comes from Forward's return and never from this.
func (h *Hub) SubscriberCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.subscribers)
}

// Shutdown broadcasts the worker-shutdown signal by closing the shutdown channel, ending every
// parked SSE handler's ShutdownC() select arm. It is idempotent (sync.Once) so a second call — or a
// call racing another — never panics on a double close.
func (h *Hub) Shutdown() {
	h.once.Do(func() { close(h.shutdown) })
}

// ShutdownC returns the receive end of the shutdown-broadcast channel the SSE handler selects on. A
// receive succeeds (the zero value, on a closed channel) once Shutdown has been called.
func (h *Hub) ShutdownC() <-chan struct{} {
	return h.shutdown
}

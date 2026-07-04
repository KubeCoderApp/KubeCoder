// Package opensession is the worker's in-process OPEN-SESSION hub: a best-effort forwarder that
// fans an open-session signal (a session name + its cwd) out to localhost SSE subscribers — the
// in-pod VS Code session-restore extension (D103, see ../../docs/api/localhost-subpath.md). The
// producer is the session manager (it Forwards one Signal on a genuine create, and on an
// open-existing request); the subscriber is the unauthenticated GET /local/sessions/events handler.
//
// It is a DELIBERATELY SEPARATE hub from notify.Hub (WK-05): notify.Hub is typed to the
// controller's AgentNotificationForward and fans every value to every /notifications subscriber, so
// multiplexing open-session signals onto it would leak them to the controller and vice-versa. This
// hub is a structural twin of notify.Hub but typed to chan Signal, so cross-delivery between the two
// channels is impossible to even compile — the strongest form of the WK-05 isolation.
//
// Delivery is best-effort with no buffering or replay (parity with notify): Forward fans a value
// out to every currently-connected subscriber with a non-blocking send and drops it when none is
// connected (or when a subscriber's channel is full). The registry is mutex-guarded so
// Subscribe/Unsubscribe (from SSE handler goroutines) and Forward (from the manager goroutine under
// its own lock) are safe concurrently.
package opensession

import "sync"

// subscriberBuffer is the per-subscriber channel buffer. A small buffer absorbs a momentary reader
// stall without blocking a producer; a full channel drops the signal (best-effort).
const subscriberBuffer = 8

// Signal is one open-session event: a session name and its resolved absolute cwd. It is the value
// the hub fans out and the SSE frame serialises — the JSON field names are EXACTLY name and cwd, the
// contract the vscode-extension consumer relies on.
type Signal struct {
	Name string `json:"name"` // the session name
	Cwd  string `json:"cwd"`  // the session's resolved absolute cwd
}

// Hub is the shared, best-effort open-session forwarder. The zero value is not usable; build one
// with New.
type Hub struct {
	mu          sync.Mutex
	subscribers map[chan Signal]struct{}

	// shutdown is the worker-shutdown broadcast the open-events SSE handler selects on: closing it
	// ends every parked GET /local/sessions/events handler promptly (http.Server.Shutdown does NOT
	// cancel in-flight request contexts, so the long-lived stream needs its own drain signal). once
	// makes the close idempotent. This mirrors notify.Hub exactly (structural twin).
	shutdown chan struct{}
	once     sync.Once
}

// New builds an empty Hub with no subscribers.
func New() *Hub {
	return &Hub{
		subscribers: map[chan Signal]struct{}{},
		shutdown:    make(chan struct{}),
	}
}

// Subscribe registers a new subscriber and returns its buffered channel. The SSE handler reads from
// this channel and MUST call Unsubscribe (with the same channel) when the client disconnects so the
// registry does not leak.
func (h *Hub) Subscribe() chan Signal {
	ch := make(chan Signal, subscriberBuffer)
	h.mu.Lock()
	h.subscribers[ch] = struct{}{}
	h.mu.Unlock()
	return ch
}

// Unsubscribe removes a subscriber registered by Subscribe. It is idempotent — unsubscribing a
// channel that is not (or no longer) registered is a no-op.
func (h *Hub) Unsubscribe(ch chan Signal) {
	h.mu.Lock()
	delete(h.subscribers, ch)
	h.mu.Unlock()
}

// Forward fans s out to every currently-connected subscriber with a non-blocking send. With no
// subscriber (or a full subscriber channel) the signal is dropped — there is no buffering or replay,
// and Forward never blocks the producer (the manager, under its own lock) on a slow/absent consumer.
func (h *Hub) Forward(s Signal) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for ch := range h.subscribers {
		select {
		case ch <- s:
		default:
			// Best-effort: a full subscriber channel drops this signal rather than blocking.
		}
	}
}

// SubscriberCount reports the number of currently-connected subscribers. The CLI's deliverability
// check reads it at emit time; note the read and the Forward are NOT atomic with a concurrent
// Subscribe/Unsubscribe (the accepted non-atomic-deliverability caveat, D103) — a subscriber
// connecting in the gap can cause a rare double-open (the extension dedups) or a rare no-open (re-run
// `kc session`).
func (h *Hub) SubscriberCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.subscribers)
}

// Shutdown broadcasts the worker-shutdown signal by closing the shutdown channel, ending every
// parked open-events SSE handler's ShutdownC() select arm. It is idempotent (sync.Once) so a second
// call — or a call racing another — never panics on a double close.
func (h *Hub) Shutdown() {
	h.once.Do(func() { close(h.shutdown) })
}

// ShutdownC returns the receive end of the shutdown-broadcast channel the SSE handler selects on. A
// receive succeeds (the zero value, on a closed channel) once Shutdown has been called.
func (h *Hub) ShutdownC() <-chan struct{} {
	return h.shutdown
}

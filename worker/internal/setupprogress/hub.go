// Package setupprogress is the in-pod view of the advisory setup sequence's progress (slice 155):
// a LEVEL — `running` or `finished` — published to subscribers on the worker's unauthenticated
// localhost bind, so an in-pod client that came up while setup was still running learns when it
// stopped. It carries no step detail: the whole document is on GET /status, and the operator-facing
// account of a failure is the controller's projection of it.
//
// It is a level and not an edge because nothing sequences a client's start against the setup
// goroutines: Subscribe hands back the current phase together with the channel, so a client that
// connects after the transition still learns it, and one that connects before receives it.
//
// The level flips only once the controller has ACKNOWLEDGED holding the advisory sequence's final
// status, on surface-③ POST /setup/final-ack — not the instant the sequence ends, and not when the
// worker wrote a /status response. Its consumer takes ONE controller read on the transition and
// never retries, and the controller learns a new setup status only by pulling /status after the
// worker's status-changed poke; a level flipped any earlier would let that read beat the
// controller's own copy of the failure and find nothing — a pull that fails after the bytes are on
// the wire evicts the controller's cache entry, so a written response is no evidence the data
// survived. The ack is, and it self-heals: an ack that never arrives leaves the level unflipped and
// the controller's next successful pull acks again.
//
// The hub mirrors notify.Hub / opensession.Hub's lifecycle (buffered per-subscriber channels, a
// mutex-guarded registry, a once-closed shutdown broadcast) and is a third typed instance of its
// own: a Phase can no more reach an open-session subscriber than an open-session signal can reach
// a /notifications one.
package setupprogress

import "sync"

// subscriberBuffer is the per-subscriber channel buffer. One value is all a subscriber can ever
// receive (the single running→finished transition), so a buffer of 1 makes the broadcast lossless
// for a subscriber that has not read yet.
const subscriberBuffer = 1

// Phase is the level a subscriber learns: the advisory setup sequence is still running, or it has
// stopped and the controller has acknowledged holding its final status. The two constants are the
// exact strings the SSE frame carries.
type Phase string

const (
	PhaseRunning  Phase = "running"
	PhaseFinished Phase = "finished"
)

// Hub is the shared setup-progress level. The zero value is not usable; build one with New.
type Hub struct {
	mu sync.Mutex
	// finished is the level itself: false until FinalStatusServed, true and immutable after.
	finished    bool
	subscribers map[chan Phase]struct{}

	// shutdown is the worker-shutdown broadcast the setup-events SSE handler selects on: closing it
	// ends every parked handler promptly (http.Server.Shutdown does NOT cancel in-flight request
	// contexts, so a long-lived stream needs its own drain signal). once makes the close idempotent.
	shutdown chan struct{}
	once     sync.Once
}

// New builds an empty Hub at phase running with no subscribers.
func New() *Hub {
	return &Hub{
		subscribers: map[chan Phase]struct{}{},
		shutdown:    make(chan struct{}),
	}
}

// FinalStatusServed records that the controller has acknowledged holding the advisory sequence's
// final status. The first call flips the level to finished and broadcasts it to every connected
// subscriber; later calls are no-ops, so the transition is announced exactly once per worker — which
// is what lets the controller ack on every later pull of a final status.
func (h *Hub) FinalStatusServed() {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.finished {
		return
	}
	h.finished = true
	for ch := range h.subscribers {
		select {
		case ch <- PhaseFinished:
		default:
			// Best-effort, as everywhere else: a subscriber that has not drained its one-slot buffer
			// already has the transition queued.
		}
	}
}

// Phase reports the current level.
func (h *Hub) Phase() Phase {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.phaseLocked()
}

// Subscribe registers a subscriber and returns the CURRENT phase together with its channel, both
// under one lock — the two cannot straddle the transition, so it is neither missed nor delivered
// twice. The channel carries at most one value (the transition to finished); a subscriber told
// `finished` at subscribe time receives nothing further on it. The caller MUST Unsubscribe (with the
// same channel) when it goes away, or the registry leaks.
func (h *Hub) Subscribe() (Phase, chan Phase) {
	ch := make(chan Phase, subscriberBuffer)
	h.mu.Lock()
	defer h.mu.Unlock()
	h.subscribers[ch] = struct{}{}
	return h.phaseLocked(), ch
}

// Unsubscribe removes a subscriber registered by Subscribe. It is idempotent.
func (h *Hub) Unsubscribe(ch chan Phase) {
	h.mu.Lock()
	delete(h.subscribers, ch)
	h.mu.Unlock()
}

// SubscriberCount reports how many subscribers are connected. Observability only (the SSE connect
// log and the tests' settle point).
func (h *Hub) SubscriberCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.subscribers)
}

// Shutdown broadcasts the worker-shutdown signal by closing the shutdown channel, ending every
// parked setup-events SSE handler's ShutdownC() select arm. It is idempotent (sync.Once).
func (h *Hub) Shutdown() {
	h.once.Do(func() { close(h.shutdown) })
}

// ShutdownC returns the receive end of the shutdown-broadcast channel the SSE handler selects on.
func (h *Hub) ShutdownC() <-chan struct{} {
	return h.shutdown
}

func (h *Hub) phaseLocked() Phase {
	if h.finished {
		return PhaseFinished
	}
	return PhaseRunning
}

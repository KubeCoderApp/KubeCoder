// Package opensession is the worker's in-process OPEN-SESSION hub: a best-effort forwarder that
// fans an open-session signal (a session name, its cwd, and the VS Code window that asked for it)
// out to localhost SSE subscribers — the in-pod VS Code session-restore extension (D103, see
// ../../docs/api/localhost-subpath.md). The producer is the session manager (it Forwards one Signal
// on a genuine create, and on an open-existing request); the subscriber is the unauthenticated
// GET /local/sessions/events handler.
//
// It is a DELIBERATELY SEPARATE hub from notify.Hub (WK-05): notify.Hub is typed to the
// controller's AgentNotificationForward and fans every value to every /notifications subscriber, so
// multiplexing open-session signals onto it would leak them to the controller and vice-versa. This
// hub MIRRORS notify.Hub's lifecycle (buffered per-subscriber channels, a mutex-guarded registry, a
// once-closed shutdown broadcast) but is typed to chan Signal, so cross-delivery between the two
// channels is impossible to even compile — the strongest form of the WK-05 isolation. It is no
// longer a structural twin: a subscriber here also DECLARES the VS Code window it speaks for, which
// notify.Hub has no analogue for and must not grow one (WK-05 isolation is about types, not shape).
//
// Delivery is best-effort with no buffering or replay (parity with notify): Forward fans a value
// out to EVERY currently-connected subscriber with a non-blocking send and drops it when none is
// connected (or when a subscriber's channel is full). The fan-out is deliberately NOT filtered by
// the declared window id — the extension is the decider and applies Accepts itself, so a window
// that declines a signal can say so in its own output channel. The declaration exists so
// DeliverableCount can answer honestly: see Accepts.
//
// The registry is mutex-guarded so Subscribe/Unsubscribe (from SSE handler goroutines) and
// Forward/DeliverableCount (from the manager goroutine under its own lock) are safe concurrently.
package opensession

import "sync"

// subscriberBuffer is the per-subscriber channel buffer. A small buffer absorbs a momentary reader
// stall without blocking a producer; a full channel drops the signal (best-effort).
const subscriberBuffer = 8

// Signal is one open-session event: a session name, its resolved absolute cwd, the id of the
// VS Code window the request originated in, and the id of the extension-launched panel it came from.
// It is the value the hub fans out and the SSE frame serialises — the JSON field names are EXACTLY
// name, cwd, windowId and launchId, the contract the vscode-extension consumer relies on. Both ids
// are OMITTED when empty, so a signal with neither (the bot's surface-③ create, or `kc` run from a
// plain pod shell) serialises byte-identically to the pre-window-id frame.
type Signal struct {
	Name string `json:"name"` // the session name
	Cwd  string `json:"cwd"`  // the session's resolved absolute cwd
	// WindowId is the opaque token identifying the VS Code window whose terminal ran `kc`
	// (KUBECODER_VSCODE_WINDOW_ID, minted and injected by the extension). Empty means "no
	// originating window", which every subscriber accepts. The worker never parses or validates it.
	WindowId string `json:"windowId,omitempty"`
	// LaunchId is the opaque token identifying the ONE extension-launched panel whose own process is
	// this `kc` (KUBECODER_VSCODE_LAUNCH_ID, minted per press of Start Claude Session and injected
	// into that panel's environment). It carries NO routing meaning — Accepts ignores it, so a signal
	// is delivered and counted exactly as it would be without one. It exists so the window that
	// minted it recognises the named session as belonging to a panel it already opened instead of
	// opening a second one. The worker never parses or validates it either.
	LaunchId string `json:"launchId,omitempty"`
}

// Accepts reports whether a subscriber that declared subscriberWindowId would act on s. It is the
// ONE statement of the routing rule, shared by DeliverableCount here and by the extension's own
// client-side filter — the two sides must agree, or `kc` reports a delivery that never happens.
//
// A subscriber accepts iff the SIGNAL carries no window id, OR the SUBSCRIBER declared none, OR the
// two are equal (verbatim compare — the id is an opaque token, never normalised). Both empty cases
// accept, which is what keeps the bot / plain-pod-shell path opening in every window and what makes
// a window whose mint failed keep opening everything rather than nothing.
func Accepts(s Signal, subscriberWindowId string) bool {
	return s.WindowId == "" || subscriberWindowId == "" || s.WindowId == subscriberWindowId
}

// Hub is the shared, best-effort open-session forwarder. The zero value is not usable; build one
// with New.
type Hub struct {
	mu sync.Mutex
	// subscribers maps each subscriber's channel to the window id it DECLARED when it subscribed
	// (empty = declared none). The value is what makes DeliverableCount routing-aware; it is never
	// consulted by Forward, which broadcasts.
	subscribers map[chan Signal]string

	// shutdown is the worker-shutdown broadcast the open-events SSE handler selects on: closing it
	// ends every parked GET /local/sessions/events handler promptly (http.Server.Shutdown does NOT
	// cancel in-flight request contexts, so the long-lived stream needs its own drain signal). once
	// makes the close idempotent. This mirrors notify.Hub exactly.
	shutdown chan struct{}
	once     sync.Once
}

// New builds an empty Hub with no subscribers.
func New() *Hub {
	return &Hub{
		subscribers: map[chan Signal]string{},
		shutdown:    make(chan struct{}),
	}
}

// Subscribe registers a new subscriber declaring windowId (the VS Code window it speaks for; empty
// declares none, i.e. it accepts every signal) and returns its buffered channel. The SSE handler
// reads from this channel and MUST call Unsubscribe (with the same channel) when the client
// disconnects so the registry does not leak. The declaration is never validated — an unparseable or
// absent one is simply an empty id, because a subscription refused is a total regression of session
// restore.
func (h *Hub) Subscribe(windowId string) chan Signal {
	ch := make(chan Signal, subscriberBuffer)
	h.mu.Lock()
	h.subscribers[ch] = windowId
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

// Forward fans s out to EVERY currently-connected subscriber with a non-blocking send, whatever
// each declared. With no subscriber (or a full subscriber channel) the signal is dropped — there is
// no buffering or replay, and Forward never blocks the producer (the manager, under its own lock) on
// a slow/absent consumer.
//
// It deliberately does NOT apply Accepts: routing is the extension's decision, so a window that
// declines a signal receives it and says so in its own output channel rather than silently never
// seeing it. Accepts governs DeliverableCount — what `kc` is TOLD — not what is sent.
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

// DeliverableCount reports how many currently-connected subscribers would ACCEPT s (Accepts). It is
// the emit-time deliverability read: `kc` prints the VS Code confirmation and exits only when it is
// non-zero, so a signal carrying a window id no live window declared reports 0 and `kc` falls back
// to attaching in place instead of confirming an open that will never happen.
//
// Zero subscribers is the degenerate case (nothing accepts). The read and the actual Forward are
// still NOT atomic with a concurrent Subscribe/Unsubscribe (the accepted non-atomic-deliverability
// caveat, D103) — a subscriber connecting in the gap can still cause a rare double-open (the
// extension dedups) or a rare no-open (re-run `kc session`). Routing-awareness does not change that.
func (h *Hub) DeliverableCount(s Signal) int {
	h.mu.Lock()
	defer h.mu.Unlock()
	n := 0
	for _, windowId := range h.subscribers {
		if Accepts(s, windowId) {
			n++
		}
	}
	return n
}

// SubscriberCount reports the number of currently-connected subscribers, whatever they declared. It
// is an OBSERVABILITY read only — the SSE handler's connect log. Deliverability does NOT come from
// it: a connected subscriber is no longer proof that a panel will appear, so use DeliverableCount
// for that and never this.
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

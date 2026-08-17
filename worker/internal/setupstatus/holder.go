// Package setupstatus holds the advisory setup status (slice 005): a mutex-guarded snapshot
// of the apt+setup-command background sequence, written by the single background setup
// goroutine and read by the HTTP server (GET /status).
//
// Unlike setupstate (the readiness gating machine), the advisory setup status never gates
// /readyz — it is purely observational. The holder is the one place the mutex discipline
// lives, mirroring how setupstate.SetupState owns its own lock.
package setupstatus

import (
	"sync"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// Holder is a thread-safe cell holding the latest advisory SetupStatus. The background setup
// goroutine is the sole writer (via Replace, and Finish for its last publish); the server reads it
// for GET /status (via Snapshot / SnapshotFinal). Snapshot returns a deep copy so a reader never
// observes a later in-place mutation.
type Holder struct {
	mu     sync.Mutex
	status *contracts.SetupStatus
	// final records that the advisory sequence has published its LAST status (Finish). It is written
	// under the same lock as the status it belongs to, so a reader that observes it holds that status
	// and not an earlier one — the ordering the localhost setup-progress level rests on (slice 155).
	final bool
	// signal is the worker-status freshness poke (status-changed) fired from inside Replace — the
	// setup half of the whole-/status signal (D097/D126). Coupling it to the sole writer means every
	// advisory publish pokes the controller without a separate call at each transition. It defaults to
	// a no-op so the Holder is usable before main.go wires the shared closure via SetSignal (and so
	// every existing New() call site keeps compiling); in-package tests set it directly. Firing under
	// h.mu is safe: the injected closure (hub.Forward) takes only the hub's own lock and never
	// re-enters the Holder.
	signal func()
}

// New returns an empty Holder. Snapshot returns nil until the first Replace.
func New() *Holder {
	return &Holder{signal: func() {}}
}

// SetSignal wires the status-changed freshness closure (called once from main.go after New). New's
// signature stays stable; this is the production-only setter (in-package tests set the field
// directly).
func (h *Holder) SetSignal(signal func()) {
	h.signal = signal
}

// Replace stores s as the current status then fires the freshness signal. The caller passes a
// freshly-built value it no longer mutates (each publish in the setup sequence builds a new
// SetupStatus + Steps slice). The signal fires AFTER the write, under h.mu, so a re-reading
// controller always observes the just-stored status (WK-08).
func (h *Holder) Replace(s *contracts.SetupStatus) {
	h.store(s, false)
}

// Finish stores s the way Replace does and marks it the advisory sequence's LAST status. The
// sequence calls it exactly once, as its final publish, and writes nothing afterwards. The flag and
// the status land under one lock and the freshness signal still fires after both — so the /status
// pull that poke provokes observes the flag as well as the status, and no state transition can slip
// between the two.
func (h *Holder) Finish(s *contracts.SetupStatus) {
	h.store(s, true)
}

func (h *Holder) store(s *contracts.SetupStatus, final bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.status = s
	if final {
		h.final = true
	}
	h.signal()
}

// Snapshot returns a deep copy of the current status, or nil when nothing has been published
// yet. The copy (new struct + new Steps slice) lets a reader serialize/inspect without holding
// the lock and without observing a later Replace.
func (h *Holder) Snapshot() *contracts.SetupStatus {
	status, _ := h.SnapshotFinal()
	return status
}

// SnapshotFinal returns Snapshot's copy together with whether the advisory sequence has finished
// publishing (Finish stored it). Reading the pair under one lock is what lets GET /status state
// exactly which status it served the controller: a caller that sees true has the sequence's terminal
// status in hand.
func (h *Holder) SnapshotFinal() (*contracts.SetupStatus, bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.status == nil {
		return nil, h.final
	}
	cp := *h.status
	if h.status.Steps != nil {
		cp.Steps = make([]contracts.SetupStep, len(h.status.Steps))
		copy(cp.Steps, h.status.Steps)
	}
	return &cp, h.final
}

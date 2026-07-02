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
// goroutine is the sole writer (via Replace); the server reads it for GET /status (via
// Snapshot). Snapshot returns a deep copy so a reader never observes a later in-place mutation.
type Holder struct {
	mu     sync.Mutex
	status *contracts.SetupStatus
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
	h.mu.Lock()
	defer h.mu.Unlock()
	h.status = s
	h.signal()
}

// Snapshot returns a deep copy of the current status, or nil when nothing has been published
// yet. The copy (new struct + new Steps slice) lets a reader serialize/inspect without holding
// the lock and without observing a later Replace.
func (h *Holder) Snapshot() *contracts.SetupStatus {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.status == nil {
		return nil
	}
	cp := *h.status
	if h.status.Steps != nil {
		cp.Steps = make([]contracts.SetupStep, len(h.status.Steps))
		copy(cp.Steps, h.status.Steps)
	}
	return &cp
}

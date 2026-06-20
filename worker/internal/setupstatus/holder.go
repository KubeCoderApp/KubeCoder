// Package setupstatus holds the advisory setup status (slice 005): a mutex-guarded snapshot
// of the apt+setup-command background sequence, written by the single background setup
// goroutine and read by the HTTP server (/status) and the ZFS status writer.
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
// goroutine is the sole writer (via Replace); the server and the status writer read it (via
// Snapshot). Snapshot returns a deep copy so a reader never observes a later in-place mutation.
type Holder struct {
	mu     sync.Mutex
	status *contracts.SetupStatus
}

// New returns an empty Holder. Snapshot returns nil until the first Replace.
func New() *Holder {
	return &Holder{}
}

// Replace stores s as the current status. The caller passes a freshly-built value it no longer
// mutates (each publish in the setup sequence builds a new SetupStatus + Steps slice).
func (h *Holder) Replace(s *contracts.SetupStatus) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.status = s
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

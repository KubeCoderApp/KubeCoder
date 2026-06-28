package session

import "sync"

// ReportRoutePath is the localhost route the SessionStart hook POSTs a started-session report to.
// It is a literal segment (distinct from the GET /local/sessions/{name} pattern; the methods differ
// and Go 1.22+ ServeMux treats the literal as more specific) mounted ONLY on the localhost listener.
const ReportRoutePath = "/local/sessions/started"

// ReportURL is the fixed loopback URL the hook curls and the handler serves. It points at the
// worker's unauthenticated localhost listener (127.0.0.1:44556, the same bind that serves /local/*),
// so the report never leaves the pod. It lives in package session (alongside the holder + report
// value) so the hook renderer in package setup reads it without a new setup->localclient import edge
// (setup already imports session). The address mirrors localclient.LocalAddr; it is a worker-private
// surface, not a wire contract.
const ReportURL = "http://127.0.0.1:44556" + ReportRoutePath

// Report is the worker-internal started-session report the SessionStart hook POSTs (decoded
// forgivingly) and the daemon folds into the registry / reads resumedFrom from. It mirrors the old
// on-disk marker's fields minus the file encoding; it is a worker-owned, non-wire shape (the
// localclient.StartRequest precedent, D082) — NOT a kubecoder-contracts type, so it adds no
// contract/drift-gate change. resumedFrom is set only when Claude actually resumed
// (source == "resume"); only sessionId + cwd + lastActivityAt fold into the registry (SessionEntry
// has no resumedFrom field).
type Report struct {
	SessionId      string
	Cwd            string
	Source         string
	ResumedFrom    string
	LastActivityAt string
}

// ReportHolder is the in-memory holding area for the most recent started-session report per session
// name. It REPLACES the on-disk per-session-name marker: it is a STANDALONE value constructed once
// in main.go, a reference to which is threaded into BOTH the Manager (for the registry folds) and
// the claude-code capability (for the resumedFrom read). It is its own mutex-guarded map so a
// handler-side Put (which runs after the manager's launch lock releases) is safe; the Manager
// additionally serializes every holder + registry read-modify-write behind its own mutex, so the
// fold is arrival-order-independent and race-free under -race.
type ReportHolder struct {
	mu      sync.Mutex
	reports map[string]Report
}

// NewReportHolder builds an empty report holder.
func NewReportHolder() *ReportHolder {
	return &ReportHolder{reports: map[string]Report{}}
}

// Put stores (last-writer-wins) the report for a session name.
func (h *ReportHolder) Put(name string, report Report) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.reports[name] = report
}

// Read returns the report stored for a session name, and whether one is present.
func (h *ReportHolder) Read(name string) (Report, bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	r, ok := h.reports[name]
	return r, ok
}

// Clear removes any report for a session name. It is the stale-id guard: the worker clears a name's
// report before relaunching it fresh (and when removing its entry) so a prior session's id can never
// be folded into the fresh launch.
func (h *ReportHolder) Clear(name string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	delete(h.reports, name)
}

// ResumedFrom returns the resumedFrom value held for a session name, or "" when no report is held
// (or the report was a fresh start). It drives the claudeCode status projection's resumedFrom field.
func (h *ReportHolder) ResumedFrom(name string) string {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.reports[name].ResumedFrom
}

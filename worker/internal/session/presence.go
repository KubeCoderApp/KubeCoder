package session

import (
	"sort"
	"sync"
	"time"
)

// ViewerGrace is how long a tmux client a VS Code window once claimed may go unclaimed before it
// counts as abandoned: six missed heartbeats from the extension's 5 s reporter, well past any GC
// pause or event-loop stall. The extension counts its window connected, and goes on claiming,
// while the window has answered its probe within the last 3 minutes, so a real disconnect is
// reaped about 3 minutes plus this grace after the window's last answer. A fixed constant,
// deliberately not a config key — nothing here needs per-env tuning.
const ViewerGrace = 30 * time.Second

// ViewerPresence is the claim table behind the phantom-attach reaper: per tmux client PID, when a
// connected VS Code window last said it was showing that client. A window POSTs the client PIDs of
// the session panels it has open (POST /local/viewers) on a heartbeat and on panel open/close, each
// report being that window's FULL snapshot of its own panels; several windows report independently,
// so claims UNION — a PID any window names is claimed, and a panel that closes simply stops being
// named until it ages out. The report carries no window identity and needs none: the worker resolves
// the client and its session from tmux, which is authoritative.
//
// Membership IS adoption, the distinction the reaper gates on. A PID in the table was claimed at
// least once, which is the precondition for ever detaching it; a client no window ever named — the
// extension absent or outdated, a hand-run `kc session attach` in a VS Code terminal, a `kubectl
// exec` shell — never enters the table and so stays out of the reaper's reach permanently. With no
// reports arriving nothing is ever adopted, which is what makes the worker half shippable ahead of
// the extension.
//
// Safe for concurrent use: the localhost handler writes it while the reaper's tick reads it.
type ViewerPresence struct {
	mu sync.Mutex
	// lastClaimed maps a tmux client PID to the instant a window last named it.
	lastClaimed map[int]time.Time
	// lastReport is the instant the last report arrived from any window, an empty one included: the
	// environment's window presence, which unlike the claims needs no panel open.
	lastReport time.Time
	// now is the clock seam (the manager's `now` idiom) so the grace window is asserted exactly
	// rather than slept through; in-package tests set it directly.
	now func() time.Time
}

// NewViewerPresence builds an empty claim table on the wall clock.
func NewViewerPresence() *ViewerPresence {
	return &ViewerPresence{lastClaimed: map[int]time.Time{}, now: time.Now}
}

// Claim records one window's snapshot of the client PIDs it is showing, each claimed as of now, and
// the report itself as that window's heartbeat. An empty snapshot (a window with no session panel
// open) claims nothing and clears nothing — a window can only ever add to the union, never speak for
// another window's panels — but it is a heartbeat all the same.
func (p *ViewerPresence) Claim(pids []int) {
	at := p.now()
	p.mu.Lock()
	defer p.mu.Unlock()
	p.lastReport = at
	for _, pid := range pids {
		p.lastClaimed[pid] = at
	}
}

// LastReport returns when the last report arrived from any window — zero when none has since the
// worker started — and whether a window is connected: one reported within ViewerGrace, the silence
// the reaper also reads as a departed viewer. Any window counts, and a report carries no identity to
// tell them apart.
func (p *ViewerPresence) LastReport() (time.Time, bool) {
	cutoff := p.now().Add(-ViewerGrace)
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.lastReport, p.lastReport.After(cutoff)
}

// Empty reports whether nothing is claimed at all — no window has ever named a client, or every
// claim has since been pruned. The reaper's tick short-circuits on it: with no reports arriving
// nothing is adopted, so there is nothing it may touch and no reason to sample tmux at all.
func (p *ViewerPresence) Empty() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return len(p.lastClaimed) == 0
}

// Retain drops every claim whose PID is not in live — the reaper's current set of attached tmux
// clients. A claim must not outlive the client it named: PIDs are recycled, so an entry that
// survived its client would let an unrelated later client inherit adopted status and be reaped on a
// stranger's silence. The bound on that is the reaper's tick rather than the client's exit: a pid
// recycled before the first tick that can see the exit does inherit the departed claim, which a
// claim protocol of bare PIDs cannot close and a detach is all it costs. Dropping a claim costs
// nothing while a window is still reporting — the next heartbeat (5 s) re-adopts the PID — which is
// also what becomes of the one claim that can name a PID that is not a tmux client yet: a panel
// still showing its picker.
func (p *ViewerPresence) Retain(live []int) {
	keep := make(map[int]bool, len(live))
	for _, pid := range live {
		keep[pid] = true
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	for pid := range p.lastClaimed {
		if !keep[pid] {
			delete(p.lastClaimed, pid)
		}
	}
}

// Unclaimed returns the adopted client PIDs — ascending, so the reaper's order is deterministic —
// that no window has claimed for at least ViewerGrace. It names candidates and nothing more: the
// jurisdiction fence (is this client a VS Code ptyHost descendant?) and the detach itself are the
// reaper's, which is this read's only caller.
func (p *ViewerPresence) Unclaimed() []int {
	cutoff := p.now().Add(-ViewerGrace)
	p.mu.Lock()
	defer p.mu.Unlock()
	var out []int
	for pid, at := range p.lastClaimed {
		if !at.After(cutoff) {
			out = append(out, pid)
		}
	}
	sort.Ints(out)
	return out
}

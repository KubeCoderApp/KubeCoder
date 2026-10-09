package session

import (
	"sync"
	"testing"
	"time"
)

// newTestPresence builds a claim table on a fake clock, so the grace window is asserted exactly
// rather than slept through. The returned func advances that clock.
func newTestPresence() (*ViewerPresence, func(time.Duration)) {
	at := time.Date(2026, 8, 9, 12, 0, 0, 0, time.UTC)
	p := NewViewerPresence()
	p.now = func() time.Time { return at }
	return p, func(d time.Duration) { at = at.Add(d) }
}

// A claimed client stays claimed for the whole grace window and becomes unclaimed once it has
// elapsed — the reap threshold, asserted on both sides of the boundary.
func TestViewerPresenceUnclaimedOnceGraceElapses(t *testing.T) {
	p, advance := newTestPresence()
	p.Claim([]int{100})

	advance(ViewerGrace - time.Second)
	if got := p.Unclaimed(); len(got) != 0 {
		t.Fatalf("unclaimed just inside the grace window = %v, want none", got)
	}

	advance(time.Second)
	got := p.Unclaimed()
	if len(got) != 1 || got[0] != 100 {
		t.Fatalf("unclaimed at the grace window = %v, want [100]", got)
	}
}

// Every report refreshes the claim, so a client a window keeps showing never ages out however long
// the window stays connected.
func TestViewerPresenceClaimRefreshes(t *testing.T) {
	p, advance := newTestPresence()
	for range 10 {
		p.Claim([]int{100})
		advance(5 * time.Second) // the reporter's heartbeat
		if got := p.Unclaimed(); len(got) != 0 {
			t.Fatalf("unclaimed while the window keeps reporting = %v, want none", got)
		}
	}

	advance(ViewerGrace)
	got := p.Unclaimed()
	if len(got) != 1 || got[0] != 100 {
		t.Fatalf("unclaimed after the reports stop = %v, want [100]", got)
	}
}

// Windows report independently and claims union: one window going quiet ages out only the clients it
// named, and the surviving window's own clients keep being claimed.
func TestViewerPresenceUnionsWindows(t *testing.T) {
	p, advance := newTestPresence()
	p.Claim([]int{100}) // window A
	p.Claim([]int{200}) // window B

	// Window A drops; window B keeps heartbeating its own panel.
	for range 7 {
		advance(5 * time.Second)
		p.Claim([]int{200})
	}

	got := p.Unclaimed()
	if len(got) != 1 || got[0] != 100 {
		t.Fatalf("unclaimed = %v, want only window A's client [100]", got)
	}

	advance(ViewerGrace)
	if got := p.Unclaimed(); len(got) != 2 || got[0] != 100 || got[1] != 200 {
		t.Fatalf("unclaimed after both windows stop = %v, want [100 200]", got)
	}
}

// A client no window ever named is not in the table at all, so it can never be named unclaimed
// however long it sits there — adoption is the reaper's precondition. An empty report (a window with
// no session panel open) says nothing: it neither adopts nor refreshes nor clears.
func TestViewerPresenceNeverClaimedStaysOutOfReach(t *testing.T) {
	p, advance := newTestPresence()

	advance(time.Hour)
	if got := p.Unclaimed(); len(got) != 0 {
		t.Fatalf("unclaimed with nothing ever claimed = %v, want none", got)
	}

	p.Claim([]int{100})
	advance(ViewerGrace - time.Second)
	p.Claim(nil) // an empty snapshot does not refresh the claim...
	if got := p.Unclaimed(); len(got) != 0 {
		t.Fatalf("unclaimed just inside the grace window = %v, want none", got)
	}
	advance(time.Second)
	if got := p.Unclaimed(); len(got) != 1 || got[0] != 100 { // ...and does not clear it either
		t.Fatalf("unclaimed after an empty report = %v, want [100]", got)
	}
}

// Retain prunes the claims whose client is gone, so a claim never outlives the client it named: a
// recycled pid enters an EMPTY table and has to be claimed on its own account before it can ever be
// named unclaimed.
func TestViewerPresenceRetainDropsClaimsForDepartedClients(t *testing.T) {
	p, advance := newTestPresence()
	p.Claim([]int{100, 200})

	p.Retain([]int{200}) // the client behind 100 has exited
	advance(ViewerGrace)
	if got := p.Unclaimed(); len(got) != 1 || got[0] != 200 {
		t.Fatalf("unclaimed after the prune = %v, want only the surviving client [200]", got)
	}

	p.Retain(nil)
	if !p.Empty() {
		t.Error("Empty after every client departed = false, want true")
	}
	advance(ViewerGrace)
	if got := p.Unclaimed(); len(got) != 0 {
		t.Errorf("unclaimed after the table was pruned empty = %v, want none", got)
	}
}

// Empty is the reaper's short-circuit: it is true until a window claims something, so with no reports
// arriving the reaper never even samples tmux.
func TestViewerPresenceEmpty(t *testing.T) {
	p, _ := newTestPresence()
	if !p.Empty() {
		t.Fatal("a fresh claim table is not Empty")
	}
	p.Claim(nil)
	if !p.Empty() {
		t.Error("an empty report made the table non-Empty; it claims nothing")
	}
	p.Claim([]int{100})
	if p.Empty() {
		t.Error("Empty after a claim = true, want false")
	}
}

// The table is written by the localhost report handler and read by the reaper's tick, so the two
// run concurrently in production. Under -race this proves the lock covers both.
func TestViewerPresenceRaceFree(t *testing.T) {
	p := NewViewerPresence()
	var wg sync.WaitGroup
	for i := range 8 {
		wg.Add(3)
		go func() { defer wg.Done(); p.Claim([]int{100 + i, 200 + i}) }()
		go func() { defer wg.Done(); p.Unclaimed() }()
		go func() {
			defer wg.Done()
			if !p.Empty() {
				p.Retain([]int{100 + i})
			}
		}()
	}
	wg.Wait()
}

// Every report is a window's heartbeat, the empty snapshot included: it stamps the last report and
// holds the window connected for exactly the grace window the reaper also uses, and an empty one
// still claims nothing.
func TestViewerPresenceEveryReportIsAHeartbeat(t *testing.T) {
	p, advance := newTestPresence()
	if last, connected := p.LastReport(); !last.IsZero() || connected {
		t.Fatalf("LastReport before any report = %v, %v; want zero, not connected", last, connected)
	}

	p.Claim(nil)
	at := p.now()
	if last, connected := p.LastReport(); !last.Equal(at) || !connected {
		t.Fatalf("LastReport after an empty report = %v, %v; want %v, connected", last, connected, at)
	}
	if !p.Empty() {
		t.Error("an empty report claimed a client")
	}

	advance(ViewerGrace - time.Second)
	if _, connected := p.LastReport(); !connected {
		t.Error("a window silent just inside the grace window reads as gone")
	}
	advance(time.Second)
	if last, connected := p.LastReport(); connected || !last.Equal(at) {
		t.Errorf("LastReport at the grace window = %v, %v; want %v, not connected", last, connected, at)
	}

	p.Claim([]int{100})
	if last, connected := p.LastReport(); !last.Equal(p.now()) || !connected {
		t.Errorf("LastReport after a panel report = %v, %v; want now, connected", last, connected)
	}
}

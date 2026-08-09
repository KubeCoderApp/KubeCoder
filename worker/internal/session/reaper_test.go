package session

import (
	"context"
	"errors"
	"reflect"
	"testing"
	"time"
)

// seams scripts the reaper's three outward capabilities: the attached tmux clients, the ptyHost
// ancestry fence and the detach. Every reaper test below runs on it plus the claim table's fake
// clock — no real tmux server, no real /proc, and the grace window asserted exactly rather than
// slept through.
type seams struct {
	clients   []tmuxClient
	listErr   error
	listCalls int
	ptyHost   map[int]bool
	detached  []string
	detachErr map[string]error
}

// drop removes a client from the scripted set, into a fresh slice so a tick already ranging over the
// old one is unaffected.
func (s *seams) drop(name string) {
	kept := make([]tmuxClient, 0, len(s.clients))
	for _, c := range s.clients {
		if c.name != name {
			kept = append(kept, c)
		}
	}
	s.clients = kept
}

func newTestReaper() (*Reaper, *seams, func(time.Duration)) {
	presence, advance := newTestPresence()
	s := &seams{ptyHost: map[int]bool{}, detachErr: map[string]error{}}
	r := &Reaper{
		presence: presence,
		interval: time.Hour, // the tests drive tick() directly; only the Run test sets a cadence
		clients: func() ([]tmuxClient, error) {
			s.listCalls++
			return s.clients, s.listErr
		},
		jurisdiction: func(pids []int) map[int]bool {
			in := map[int]bool{}
			for _, pid := range pids {
				if s.ptyHost[pid] {
					in[pid] = true
				}
			}
			return in
		},
		detach: func(name string) error {
			if err := s.detachErr[name]; err != nil {
				return err
			}
			s.detached = append(s.detached, name)
			s.drop(name) // a detached client exits, so it leaves the client set as it does in production
			return nil
		},
	}
	return r, s, advance
}

// The target bug: a VS Code window disconnects, its claims stop, and the ptyHost keeps the client
// attached — so the reaper detaches it once the grace window has elapsed, and not one tick before.
func TestReaperDetachesAdoptedClientOnceUnclaimed(t *testing.T) {
	r, s, advance := newTestReaper()
	s.clients = []tmuxClient{{pid: 100, name: "/dev/pts/4", session: "claude"}}
	s.ptyHost = map[int]bool{100: true}
	r.presence.Claim([]int{100})

	advance(ViewerGrace - time.Second)
	r.tick()
	if len(s.detached) != 0 {
		t.Fatalf("detached inside the grace window = %v, want none", s.detached)
	}

	advance(time.Second)
	r.tick()
	if len(s.detached) != 1 || s.detached[0] != "/dev/pts/4" {
		t.Fatalf("detached at the grace window = %v, want [/dev/pts/4]", s.detached)
	}
}

// Adoption is the precondition: a ptyHost client no window ever claimed — the extension absent or
// outdated, or a hand-run `kc session attach` in a VS Code terminal — is never touched, however long
// it sits there.
func TestReaperLeavesNeverClaimedClient(t *testing.T) {
	r, s, advance := newTestReaper()
	s.clients = []tmuxClient{
		{pid: 100, name: "/dev/pts/4", session: "claude"},
		{pid: 200, name: "/dev/pts/5", session: "claude-2"},
	}
	s.ptyHost = map[int]bool{100: true, 200: true}
	r.presence.Claim([]int{100}) // only the first panel was ever reported

	advance(time.Hour)
	r.tick()
	if len(s.detached) != 1 || s.detached[0] != "/dev/pts/4" {
		t.Fatalf("detached = %v, want only the adopted client [/dev/pts/4]", s.detached)
	}
}

// The jurisdiction fence: a client that is not a ptyHost descendant — a `kubectl exec` or an SSH
// attach — is never detached even when the claim table names it, because the worker cannot measure
// liveness for a client it did not parent and a detach would kick the operator out of a live shell.
func TestReaperLeavesClientOutsideJurisdiction(t *testing.T) {
	r, s, advance := newTestReaper()
	s.clients = []tmuxClient{
		{pid: 100, name: "/dev/pts/4", session: "claude"},
		{pid: 300, name: "/dev/pts/9", session: "claude"},
	}
	s.ptyHost = map[int]bool{100: true} // 300 is parented by sshd
	r.presence.Claim([]int{100, 300})

	advance(ViewerGrace)
	r.tick()
	if len(s.detached) != 1 || s.detached[0] != "/dev/pts/4" {
		t.Fatalf("detached = %v, want only the ptyHost client [/dev/pts/4]", s.detached)
	}
}

// Reconnect-before-reap, the case that defeated the earlier tunnel-count design: a new window
// connects and claims its own client while the old orphan's claims have stopped. Only the orphan is
// reaped — "someone is on the tunnel" never rescues it.
func TestReaperReapsOnlyTheOrphanAfterAReconnect(t *testing.T) {
	r, s, advance := newTestReaper()
	s.clients = []tmuxClient{
		{pid: 100, name: "/dev/pts/4", session: "claude"},
		{pid: 200, name: "/dev/pts/7", session: "claude"},
	}
	s.ptyHost = map[int]bool{100: true, 200: true}
	r.presence.Claim([]int{100}) // the old window, before it dropped

	for range 7 { // the new window heartbeats its own panel across the grace window
		advance(5 * time.Second)
		r.presence.Claim([]int{200})
		r.tick()
	}
	if len(s.detached) != 1 || s.detached[0] != "/dev/pts/4" {
		t.Fatalf("detached = %v, want only the orphan [/dev/pts/4]", s.detached)
	}
}

// A claim must not outlive the client it named, and the tick that sees the exit is what enforces it:
// the panel behind pid 100 closes, that tick prunes the claim, and a client that later inherits the
// pid is NOT reaped on the departed window's silence. Recycling ahead of that tick is the case bare-
// PID claims cannot separate.
func TestReaperPrunesClaimOnceATickSeesTheClientExit(t *testing.T) {
	r, s, advance := newTestReaper()
	s.clients = []tmuxClient{
		{pid: 100, name: "/dev/pts/4", session: "claude"},
		{pid: 200, name: "/dev/pts/5", session: "claude-2"},
	}
	s.ptyHost = map[int]bool{100: true, 200: true}
	r.presence.Claim([]int{100, 200})

	// The panel behind 100 is closed: its client is gone and the window's next report names only 200.
	s.clients = s.clients[1:]
	advance(5 * time.Second)
	r.presence.Claim([]int{200})
	r.tick()

	// A later client inherits the pid. It is a ptyHost client, but nobody ever claimed IT.
	s.clients = append(s.clients, tmuxClient{pid: 100, name: "/dev/pts/9", session: "claude-3"})
	for range 7 {
		advance(5 * time.Second)
		r.presence.Claim([]int{200})
		r.tick()
	}
	if len(s.detached) != 0 {
		t.Fatalf("detached = %v, want none — the recycled pid inherited a dead client's adoption", s.detached)
	}
}

// A failed client query is not evidence that a viewer is gone: the tick detaches nothing AND prunes
// nothing, so the claims it could not check survive to be judged on the next tick that can see.
func TestReaperReapsNothingWhenItCannotSeeTheClients(t *testing.T) {
	r, s, advance := newTestReaper()
	s.clients = []tmuxClient{{pid: 100, name: "/dev/pts/4", session: "claude"}}
	s.ptyHost = map[int]bool{100: true}
	r.presence.Claim([]int{100})
	s.listErr = errors.New("no server running")

	advance(ViewerGrace)
	r.tick()
	if len(s.detached) != 0 {
		t.Fatalf("detached while the client query failed = %v, want none", s.detached)
	}
	if got := r.presence.Unclaimed(); len(got) != 1 || got[0] != 100 {
		t.Fatalf("claims after a failed query = %v, want [100] kept (a failed query prunes nothing)", got)
	}

	s.listErr = nil
	r.tick()
	if len(s.detached) != 1 || s.detached[0] != "/dev/pts/4" {
		t.Fatalf("detached once the query recovered = %v, want [/dev/pts/4]", s.detached)
	}
}

// With no window ever reporting — the extension absent, or not yet shipped — nothing is adopted, so
// the reaper does not even sample tmux. That is what makes the worker half shippable on its own.
func TestReaperWithNoClaimsNeverSamplesTmux(t *testing.T) {
	r, s, advance := newTestReaper()
	s.clients = []tmuxClient{{pid: 100, name: "/dev/pts/4", session: "claude"}}
	s.ptyHost = map[int]bool{100: true}

	advance(time.Hour)
	r.tick()
	if s.listCalls != 0 {
		t.Fatalf("tmux sampled %d times with nothing claimed, want 0", s.listCalls)
	}
	if len(s.detached) != 0 {
		t.Fatalf("detached = %v, want none", s.detached)
	}
}

// A detach that fails is logged and skipped, never fatal to the round: the round's other reapable
// clients are still detached.
func TestReaperContinuesPastAFailedDetach(t *testing.T) {
	r, s, advance := newTestReaper()
	s.clients = []tmuxClient{
		{pid: 100, name: "/dev/pts/4", session: "claude"},
		{pid: 200, name: "/dev/pts/5", session: "claude-2"},
	}
	s.ptyHost = map[int]bool{100: true, 200: true}
	s.detachErr["/dev/pts/4"] = errors.New("can't find client")
	r.presence.Claim([]int{100, 200})

	advance(ViewerGrace)
	r.tick()
	if len(s.detached) != 1 || s.detached[0] != "/dev/pts/5" {
		t.Fatalf("detached = %v, want the second client [/dev/pts/5] despite the first failing", s.detached)
	}
}

// Every test above builds a Reaper literally, so the shipped one — the only caller of the real tmux
// and /proc leaves — is what this asserts: main.go's reaper reads the claim table the localhost route
// writes, ticks on the ruled interval, and carries the three production seams.
func TestNewReaperCarriesTheProductionSeams(t *testing.T) {
	presence := NewViewerPresence()
	r := NewReaper(presence)

	if r.presence != presence {
		t.Error("NewReaper does not hold the claim table it was given — it would read claims nobody makes")
	}
	if r.interval != ViewerReapInterval {
		t.Errorf("interval = %v, want ViewerReapInterval (%v)", r.interval, ViewerReapInterval)
	}
	same := func(got, want any) bool {
		return reflect.ValueOf(got).Pointer() == reflect.ValueOf(want).Pointer()
	}
	if !same(r.clients, listTmuxClients) {
		t.Error("clients is not listTmuxClients — the error-propagating query is what makes a blind tick reap nothing")
	}
	if !same(r.jurisdiction, ptyHostDescendants) {
		t.Error("jurisdiction is not ptyHostDescendants — the fence is what keeps an exec or SSH client out of reach")
	}
	if !same(r.detach, detachTmuxClient) {
		t.Error("detach is not detachTmuxClient")
	}
}

// Run ticks on its interval and returns on context cancellation (the shared background context
// serveLoop cancels ahead of the listener drain).
func TestReaperRunTicksUntilCancelled(t *testing.T) {
	presence, advance := newTestPresence()
	presence.Claim([]int{100})
	advance(ViewerGrace)

	detached := make(chan string, 4)
	r := &Reaper{
		presence: presence,
		interval: time.Millisecond,
		clients:  func() ([]tmuxClient, error) { return []tmuxClient{{pid: 100, name: "/dev/pts/4"}}, nil },
		jurisdiction: func(pids []int) map[int]bool {
			// Honours its argument like every other fake here: the seam returns only pids it was handed.
			in := map[int]bool{}
			for _, pid := range pids {
				in[pid] = true
			}
			return in
		},
		detach: func(name string) error { detached <- name; return nil },
	}

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); r.Run(ctx) }()

	select {
	case name := <-detached:
		if name != "/dev/pts/4" {
			t.Fatalf("Run detached %q, want /dev/pts/4", name)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Run never ticked")
	}

	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Run did not return on context cancellation")
	}
}

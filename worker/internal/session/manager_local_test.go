package session

import (
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// fakeSummarizer is a scripted summarizer: it returns the hint mapped by sessionId (nil when
// absent) and records every call so a test can assert List never calls it.
type fakeSummarizer struct {
	bySession map[string]string
	calls     int
}

func (f *fakeSummarizer) Summarize(name, sessionId, cwd string) *string {
	f.calls++
	if hint, ok := f.bySession[sessionId]; ok {
		s := hint
		return &s
	}
	return nil
}

// seedTwo seeds a registry with two entries: "claude" (older) and "claude-2" (more recent),
// both running, and returns the manager wired with the fake summarizer + both names alive.
func seedTwo(t *testing.T, l *fakeLauncher, sum *fakeSummarizer) *Manager {
	t.Helper()
	m, _, _ := newManager(t, l)
	m.summarizer = sum
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	state := contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: "/work/proj", LastActivityAt: older, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-b", Cwd: "/work/proj", LastActivityAt: newer, Status: contracts.SessionRegistryStatusWasRunning},
	}}
	if err := WriteRegistry(state); err != nil {
		t.Fatal(err)
	}
	l.setAlive("claude", true)
	l.setAlive("claude-2", true)
	return m
}

// TS-03-01: ListLocal surfaces the present summary, leaves the absent one nil, ordered
// most-recently-active first; was-running never surfaces.
func TestListLocalSummaryAndOrder(t *testing.T) {
	l := newFakeLauncher()
	sum := &fakeSummarizer{bySession: map[string]string{"sess-b": "recent work"}}
	m := seedTwo(t, l, sum)

	resp := m.ListLocal()
	if len(resp.Sessions) != 2 {
		t.Fatalf("ListLocal len = %d, want 2", len(resp.Sessions))
	}
	// most-recently-active first => claude-2 (newer) then claude.
	if resp.Sessions[0].Name != "claude-2" || resp.Sessions[1].Name != "claude" {
		t.Fatalf("order = [%s,%s], want [claude-2,claude]", resp.Sessions[0].Name, resp.Sessions[1].Name)
	}
	if resp.Sessions[0].Summary == nil || *resp.Sessions[0].Summary != "recent work" {
		t.Fatalf("claude-2 summary = %v, want \"recent work\"", resp.Sessions[0].Summary)
	}
	if resp.Sessions[1].Summary != nil {
		t.Fatalf("claude summary = %v, want nil", *resp.Sessions[1].Summary)
	}
	// State derived from tmux liveness; was-running never surfaces.
	for _, v := range resp.Sessions {
		if v.State != contracts.SessionStateRunning {
			t.Fatalf("%s state = %s, want running (both alive)", v.Name, v.State)
		}
		if v.State != contracts.SessionStateRunning && v.State != contracts.SessionStateStopped {
			t.Fatalf("%s state %q is not a live state", v.Name, v.State)
		}
	}
}

// TS-03-02: a summarizer that misses everything yields nil summaries and no error (best-effort).
func TestListLocalAllNil(t *testing.T) {
	l := newFakeLauncher()
	sum := &fakeSummarizer{bySession: map[string]string{}}
	m := seedTwo(t, l, sum)

	resp := m.ListLocal()
	for _, v := range resp.Sessions {
		if v.Summary != nil {
			t.Fatalf("%s summary = %q, want nil", v.Name, *v.Summary)
		}
	}
}

// TS-03-03: Status(known) returns the interactive unified snapshot — mode interactive, name/cwd from
// the registry, and `attached` from the daemon-side attach detection (the injected seam); an unknown
// name returns ErrUnknownSession (the server maps it to 404). No summary, no headless fields.
func TestStatusInteractive(t *testing.T) {
	l := newFakeLauncher()
	m := seedTwo(t, l, &fakeSummarizer{})
	l.setAttached("claude", true) // a tmux client is attached to claude, not claude-2

	snap, err := m.Status("claude")
	if err != nil {
		t.Fatalf("Status(claude): %v", err)
	}
	if snap.Name != "claude" || snap.Mode != contracts.SessionModeInteractive {
		t.Fatalf("Status(claude) = %+v, want name=claude mode=interactive", snap)
	}
	if snap.Attached == nil || !*snap.Attached {
		t.Errorf("Status(claude).Attached = %v, want true (a client is attached)", snap.Attached)
	}
	if snap.Status != nil || snap.Turn != nil || snap.SessionId != nil {
		t.Errorf("Status(claude) carries headless fields, want none: %+v", snap)
	}

	snap2, err := m.Status("claude-2")
	if err != nil {
		t.Fatalf("Status(claude-2): %v", err)
	}
	if snap2.Attached == nil || *snap2.Attached {
		t.Errorf("Status(claude-2).Attached = %v, want false (no client attached)", snap2.Attached)
	}

	if _, err := m.Status("nope"); !IsUnknownSession(err) {
		t.Fatalf("Status(nope) err = %v, want ErrUnknownSession", err)
	}
}

// reentrantSummarizer re-enters the manager during Summarize (it calls m.List(), which acquires
// m.mu), so it proves ListLocal runs the summarize OFF the manager mutex — if the summarize still
// held m.mu, this re-entrant List would deadlock.
type reentrantSummarizer struct {
	m *Manager
}

func (r *reentrantSummarizer) Summarize(name, sessionId, cwd string) *string {
	r.m.List() // re-enter the manager; deadlocks if ListLocal still holds m.mu
	h := "hint:" + name
	return &h
}

// TS-06-03 (WK-08): a summarizer that re-enters the manager (m.List, taking m.mu) does NOT deadlock
// under ListLocal — proving the summarize runs from a snapshot with m.mu released. The returned
// views still carry the fake's hint, ordered most-recently-active first.
func TestListLocalGetSummarizeOffLock(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	m.summarizer = &reentrantSummarizer{m: m}
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: "/work/proj", LastActivityAt: older, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-b", Cwd: "/work/proj", LastActivityAt: newer, Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)
	l.setAlive("claude-2", true)

	// ListLocal must not deadlock — a summarize under m.mu would hang the re-entrant m.List() forever.
	done := make(chan contracts.SessionListResponse, 1)
	go func() { done <- m.ListLocal() }()
	var resp contracts.SessionListResponse
	select {
	case resp = <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("ListLocal deadlocked — summarize must run OFF the manager mutex (WK-08)")
	}
	if len(resp.Sessions) != 2 {
		t.Fatalf("ListLocal len = %d, want 2", len(resp.Sessions))
	}
	// Most-recently-active first: claude-2 then claude; each carries the fake's re-entrant hint.
	if resp.Sessions[0].Name != "claude-2" || resp.Sessions[1].Name != "claude" {
		t.Fatalf("order = [%s,%s], want [claude-2,claude]", resp.Sessions[0].Name, resp.Sessions[1].Name)
	}
	if resp.Sessions[0].Summary == nil || *resp.Sessions[0].Summary != "hint:claude-2" {
		t.Errorf("claude-2 summary = %v, want hint:claude-2", resp.Sessions[0].Summary)
	}
}

// TS-03-04: List (surface ③) never calls the summarizer — no regression to the summary-absent
// boundary.
func TestListDoesNotCallSummarizer(t *testing.T) {
	l := newFakeLauncher()
	sum := &fakeSummarizer{bySession: map[string]string{"sess-a": "x", "sess-b": "y"}}
	m := seedTwo(t, l, sum)

	resp := m.List()
	if sum.calls != 0 {
		t.Fatalf("List called the summarizer %d times, want 0", sum.calls)
	}
	for _, v := range resp.Sessions {
		if v.Summary != nil {
			t.Fatalf("List view %s carries a summary %q, want absent", v.Name, *v.Summary)
		}
	}
}

package headless

import (
	"context"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// scriptedTitler maps a sessionId to a title, else the name — the session package's fake-titler
// idiom, declared here too because the engine takes the seam by interface and this package's
// tests must never read a real transcript.
type scriptedTitler struct {
	bySession map[string]string
}

func (f *scriptedTitler) Title(name, sessionId, cwd string) string {
	if title, ok := f.bySession[sessionId]; ok {
		return title
	}
	return name
}

// Every engine boundary threads the CAPTURED Claude sessionId (plus name and cwd) to the title
// derivation: before the first turn the title is the name; after a turn captures the id, the
// snapshot and the list view both carry the id-derived title.
func TestSnapshotsCarryDerivedTitle(t *testing.T) {
	e, sp := newTestEngine(t)
	e.titler = &scriptedTitler{bySession: map[string]string{"sess-1": "fix the auth flow"}}

	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if snap.Title != "claude" {
		t.Fatalf("create-time title = %q, want the name (no sessionId yet)", snap.Title)
	}

	runOneTurn(t, e, sp, snap.Name, "sess-1", "done")

	got, err := e.GetSession(context.Background(), snap.Name, nil)
	if err != nil {
		t.Fatalf("GetSession: %v", err)
	}
	if got.Title != "fix the auth flow" {
		t.Errorf("GetSession title = %q, want the sessionId-derived title", got.Title)
	}
	views := e.ListViews()
	if len(views) != 1 || views[0].Title != "fix the auth flow" {
		t.Errorf("ListViews titles = %+v, want the sessionId-derived title", views)
	}
}

// reentrantEngineTitler re-enters the engine during Title (End on an unknown name takes e.mu as a
// no-op), so it proves the calling boundary derives the title OFF e.mu — if the caller still held
// the lock, the re-entrant call would deadlock. It never touches a file.
type reentrantEngineTitler struct {
	e *Engine
}

func (r *reentrantEngineTitler) Title(name, sessionId, cwd string) string {
	_ = r.e.End("re-entrancy-probe") // takes e.mu; deadlocks if the caller still holds it
	return "title:" + name
}

// WK-08's lock rule, enforced on the ENGINE for the first time (its other snapshot fields are all
// in-memory, so it never had an off-lock enrich step to guard): a title derivation that re-enters
// the engine must not deadlock under any boundary that hands out a SessionView or StatusSnapshot —
// ListViews, Create, GetSession's no-wait return, its waitMs-bound return (the snapshot() path)
// and its wake-on-idle re-snapshot. Structural, not timing: -race proves nothing about lock-hold
// duration, and a lock-held whole-file read would ship green without this.
func TestTitleDerivedOffTheEngineMutex(t *testing.T) {
	guard := func(t *testing.T, name string, drive func() string) {
		t.Helper()
		done := make(chan string, 1)
		go func() { done <- drive() }()
		select {
		case title := <-done:
			if title == "" {
				t.Fatalf("%s returned an empty title, want the fake's derived value", name)
			}
		case <-time.After(3 * time.Second):
			t.Fatalf("%s deadlocked — the title derivation must run OFF the engine mutex", name)
		}
	}

	t.Run("Create", func(t *testing.T) {
		e, _ := newTestEngine(t)
		e.titler = &reentrantEngineTitler{e: e}
		guard(t, "Create", func() string {
			snap, err := e.Create(contracts.HeadlessCreateRequest{})
			if err != nil {
				return ""
			}
			return snap.Title
		})
	})

	t.Run("ListViews", func(t *testing.T) {
		e, _ := newTestEngine(t)
		e.titler = &reentrantEngineTitler{e: e}
		if _, err := e.Create(contracts.HeadlessCreateRequest{}); err != nil {
			t.Fatalf("Create: %v", err)
		}
		guard(t, "ListViews", func() string { return e.ListViews()[0].Title })
	})

	t.Run("GetSession no-wait", func(t *testing.T) {
		e, _ := newTestEngine(t)
		e.titler = &reentrantEngineTitler{e: e}
		snap, err := e.Create(contracts.HeadlessCreateRequest{})
		if err != nil {
			t.Fatalf("Create: %v", err)
		}
		guard(t, "GetSession", func() string {
			s, err := e.GetSession(context.Background(), snap.Name, nil)
			if err != nil {
				return ""
			}
			return s.Title
		})
	})

	t.Run("GetSession waitMs bound (snapshot)", func(t *testing.T) {
		e, sp := newTestEngine(t)
		e.titler = &reentrantEngineTitler{e: e}
		// An immediately-ready timer: the busy session's long-poll hits the waitMs bound at once
		// and returns through e.snapshot — the fourth snapshot producer.
		ready := make(chan time.Time, 1)
		ready <- time.Time{}
		e.after = func(time.Duration) <-chan time.Time { return ready }
		snap, err := e.Create(contracts.HeadlessCreateRequest{})
		if err != nil {
			t.Fatalf("Create: %v", err)
		}
		if err := e.Send(snap.Name, "go", false); err != nil {
			t.Fatalf("Send: %v", err)
		}
		sp.next(t) // the turn is in flight; the session stays busy
		wm := 10
		guard(t, "GetSession(waitMs)", func() string {
			s, err := e.GetSession(context.Background(), snap.Name, &wm)
			if err != nil {
				return ""
			}
			return s.Title
		})
	})

	t.Run("GetSession wake-on-idle", func(t *testing.T) {
		e, sp := newTestEngine(t)
		e.titler = &reentrantEngineTitler{e: e}
		// A never-firing timer, so the return must come through the notify-loop re-snapshot.
		e.after = func(time.Duration) <-chan time.Time { return make(chan time.Time) }
		snap, err := e.Create(contracts.HeadlessCreateRequest{})
		if err != nil {
			t.Fatalf("Create: %v", err)
		}
		if err := e.Send(snap.Name, "go", false); err != nil {
			t.Fatalf("Send: %v", err)
		}
		p := sp.next(t)
		wm := 10_000
		done := make(chan string, 1)
		go func() {
			s, err := e.GetSession(context.Background(), snap.Name, &wm)
			if err != nil {
				done <- ""
				return
			}
			done <- s.Title
		}()
		p.emit(`{"type":"result","result":"ok"}`) // busy → idle wakes the long-poll
		select {
		case title := <-done:
			if title != "title:"+snap.Name {
				t.Fatalf("wake-on-idle title = %q, want the fake's derived value", title)
			}
		case <-time.After(3 * time.Second):
			t.Fatal("GetSession wake-on-idle deadlocked — the re-snapshot must be titled OFF the engine mutex")
		}
	})
}

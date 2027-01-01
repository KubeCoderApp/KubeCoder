package headless

import (
	"context"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// listedWorking is the named session's `working` on the engine's list.
func listedWorking(t *testing.T, e *Engine, name string) bool {
	t.Helper()
	for _, v := range e.ListViews() {
		if v.Name == name {
			return v.Working
		}
	}
	t.Fatalf("no headless view named %q", name)
	return false
}

// A headless row is working exactly while a turn is in flight: not after create, working once a
// message is sent and while it is being interrupted, not once the turn has resolved.
func TestListViewsWorkingFollowsTheTurn(t *testing.T) {
	e, sp := newTestEngine(t)
	sp.hold = make(chan struct{}) // keeps runTurn parked in spawn, so the turn cannot resolve early
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if listedWorking(t, e, snap.Name) {
		t.Fatal("a freshly created session lists as working")
	}

	if err := e.Send(snap.Name, "long task", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	if !listedWorking(t, e, snap.Name) {
		t.Fatal("a busy session lists as not working")
	}

	if err := e.Interrupt(snap.Name); err != nil {
		t.Fatalf("Interrupt: %v", err)
	}
	p.waitKilled(t)
	if !listedWorking(t, e, snap.Name) {
		t.Fatal("an interrupting session lists as not working")
	}

	close(sp.hold)
	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	if _, res, _ := collect(t, ch); res == nil {
		t.Fatal("the interrupted turn never resolved")
	}
	if listedWorking(t, e, snap.Name) {
		t.Fatal("a session whose turn resolved still lists as working")
	}
}

// A send and an interrupt each poke the controller once, because each moves the session's `working`;
// a rejected send and an interrupt with nothing in flight move nothing and poke nothing.
func TestSendAndInterruptPoke(t *testing.T) {
	e, sp, c := pokingEngine(t)
	sp.hold = make(chan struct{})
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if err := e.Interrupt(snap.Name); err != nil {
		t.Fatalf("Interrupt(idle): %v", err)
	}
	if c.count() != 1 {
		t.Fatalf("pokes after create + an idle interrupt = %d, want 1", c.count())
	}

	if err := e.Send(snap.Name, "long task", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	if c.count() != 2 {
		t.Fatalf("pokes after Send = %d, want 2", c.count())
	}
	if err := e.Send(snap.Name, "again", false); !IsBusy(err) {
		t.Fatalf("Send to a busy session = %v, want ErrBusy", err)
	}
	if c.count() != 2 {
		t.Fatalf("pokes after a rejected Send = %d, want 2", c.count())
	}

	if err := e.Interrupt(snap.Name); err != nil {
		t.Fatalf("Interrupt: %v", err)
	}
	if c.count() != 3 {
		t.Fatalf("pokes after Interrupt = %d, want 3", c.count())
	}

	p.waitKilled(t)
	close(sp.hold)
	c.waitFor(t, 4, "the interrupted turn's resolution")
}

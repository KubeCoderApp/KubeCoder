package headless

import (
	"context"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// The headless half of the environment's use holds a turn exactly while one is in flight: not with
// no session or after create, held while a message is being answered and while it is being
// interrupted, released once the turn has resolved.
func TestTurnInFlightFollowsTheTurn(t *testing.T) {
	e, sp := newTestEngine(t)
	sp.hold = make(chan struct{})
	if e.TurnInFlight() {
		t.Fatal("TurnInFlight with no session = true")
	}
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if e.TurnInFlight() {
		t.Fatal("TurnInFlight after create = true")
	}

	if err := e.Send(snap.Name, "long task", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	if !e.TurnInFlight() {
		t.Fatal("TurnInFlight while busy = false")
	}

	if err := e.Interrupt(snap.Name); err != nil {
		t.Fatalf("Interrupt: %v", err)
	}
	p.waitKilled(t)
	if !e.TurnInFlight() {
		t.Fatal("TurnInFlight while interrupting = false")
	}

	close(sp.hold)
	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	if _, res, _ := collect(t, ch); res == nil {
		t.Fatal("the interrupted turn never resolved")
	}
	if e.TurnInFlight() {
		t.Fatal("TurnInFlight once the turn resolved = true")
	}
}

// LastMessage is the newest of the sessions' own clocks — the instant their views carry — and zero
// with no session.
func TestLastMessageIsTheNewestSessionClock(t *testing.T) {
	e, _ := newTestEngine(t)
	if got := e.LastMessage(); !got.IsZero() {
		t.Fatalf("LastMessage with no session = %v, want zero", got)
	}
	clock := time.Date(2026, 10, 9, 8, 0, 0, 0, time.UTC)
	e.now = func() time.Time { return clock }
	if _, err := e.Create(contracts.HeadlessCreateRequest{}); err != nil {
		t.Fatalf("Create: %v", err)
	}
	clock = clock.Add(time.Minute)
	if _, err := e.Create(contracts.HeadlessCreateRequest{}); err != nil {
		t.Fatalf("Create: %v", err)
	}

	got := e.LastMessage()
	if !got.Equal(clock) {
		t.Errorf("LastMessage = %v, want the newer session's clock %v", got, clock)
	}
	var newestView time.Time
	for _, v := range e.ListViews() {
		if v.LastActivityAt.After(newestView) {
			newestView = v.LastActivityAt
		}
	}
	if !got.Equal(newestView) {
		t.Errorf("LastMessage = %v, the views' newest lastActivityAt = %v; they read the same clock", got, newestView)
	}
}

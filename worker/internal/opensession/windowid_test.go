package opensession

import (
	"encoding/json"
	"testing"
	"time"
)

// The accept predicate, exhaustively: {signal id empty, set} × {subscriber declared none, declared
// matching, declared differing}. Both empty cases accept — that is what keeps the bot / plain-shell
// path opening in every window and what makes a window whose mint failed keep opening everything.
//
// The LOAD-BEARING row is "signal set / subscriber differing => reject": before routing-aware
// deliverability, a signal naming a window nobody claims was still counted as deliverable, so `kc`
// printed the VS Code confirmation and exited while no panel ever appeared.
func TestAcceptsPredicate(t *testing.T) {
	cases := []struct {
		name       string
		signalId   string
		declaredId string
		want       bool
	}{
		{"no signal id, subscriber declared none", "", "", true},
		{"no signal id, subscriber declared one", "", "win-a", true},
		{"signal id, subscriber declared none", "win-a", "", true},
		{"signal id, subscriber declared the same", "win-a", "win-a", true},
		{"signal id, subscriber declared a different one", "win-a", "win-b", false},
		// The compare is verbatim on an opaque token — no trimming, no case folding.
		{"ids differ only in case", "WIN-A", "win-a", false},
		{"ids differ only in surrounding space", "win-a", " win-a", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := Accepts(Signal{Name: "claude", Cwd: "/work/proj", WindowId: tc.signalId}, tc.declaredId); got != tc.want {
				t.Errorf("Accepts(signal %q, declared %q) = %v, want %v", tc.signalId, tc.declaredId, got, tc.want)
			}
		})
	}
}

// DeliverableCount counts only the subscribers that would ACCEPT the signal — the emit-time read
// `kc`'s confirmation hangs off. Same matrix as the predicate, driven through a real registry.
func TestDeliverableCountCountsOnlyAccepting(t *testing.T) {
	cases := []struct {
		name     string
		declared []string // one entry per connected subscriber
		signalId string
		want     int
	}{
		{"zero subscribers, no signal id", nil, "", 0},
		{"zero subscribers, signal id", nil, "win-a", 0},
		{"one undeclared subscriber, no signal id", []string{""}, "", 1},
		{"one undeclared subscriber, signal id", []string{""}, "win-a", 1},
		{"one matching subscriber", []string{"win-a"}, "win-a", 1},
		// The failure Q11 exists to remove: a window IS connected, and it will not act on this signal.
		{"one differing subscriber", []string{"win-b"}, "win-a", 0},
		{"declared subscriber, no signal id", []string{"win-b"}, "", 1},
		{"mixed: matching + differing + undeclared", []string{"win-a", "win-b", ""}, "win-a", 2},
		{"mixed: all differing", []string{"win-b", "win-c"}, "win-a", 0},
		{"mixed, no signal id: every subscriber accepts", []string{"win-a", "win-b", ""}, "", 3},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			h := New()
			for _, declared := range tc.declared {
				sub := h.Subscribe(declared)
				defer h.Unsubscribe(sub)
			}
			got := h.DeliverableCount(Signal{Name: "claude", Cwd: "/work/proj", WindowId: tc.signalId})
			if got != tc.want {
				t.Errorf("DeliverableCount = %d, want %d", got, tc.want)
			}
			// SubscriberCount stays the plain connected count — it is observability, not deliverability,
			// and the two must be free to disagree.
			if h.SubscriberCount() != len(tc.declared) {
				t.Errorf("SubscriberCount = %d, want %d (the plain connected count)", h.SubscriberCount(), len(tc.declared))
			}
		})
	}
}

// Forward still BROADCASTS: a subscriber that would not accept the signal still receives the frame,
// because routing is the extension's decision (it applies the same predicate and logs the skip).
// Only DeliverableCount is routing-aware.
func TestForwardBroadcastsRegardlessOfDeclaration(t *testing.T) {
	h := New()
	matching := h.Subscribe("win-a")
	differing := h.Subscribe("win-b")
	undeclared := h.Subscribe("")
	defer h.Unsubscribe(matching)
	defer h.Unsubscribe(differing)
	defer h.Unsubscribe(undeclared)

	s := Signal{Name: "claude", Cwd: "/work/proj", WindowId: "win-a"}
	if got := h.DeliverableCount(s); got != 2 {
		t.Fatalf("DeliverableCount = %d, want 2 (matching + undeclared)", got)
	}
	h.Forward(s)

	for name, ch := range map[string]chan Signal{"matching": matching, "differing": differing, "undeclared": undeclared} {
		select {
		case got := <-ch:
			if got != s {
				t.Errorf("%s subscriber got %+v, want %+v", name, got, s)
			}
		case <-time.After(time.Second):
			t.Errorf("%s subscriber received nothing (Forward must broadcast)", name)
		}
	}
}

// The frame contract: windowId rides alongside name and cwd when set, and is OMITTED when empty so a
// signal with no originating window serialises byte-identically to the pre-window-id frame.
func TestSignalJSONOmitsEmptyWindowId(t *testing.T) {
	withId, err := json.Marshal(Signal{Name: "claude", Cwd: "/work/proj", WindowId: "win-a"})
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	if want := `{"name":"claude","cwd":"/work/proj","windowId":"win-a"}`; string(withId) != want {
		t.Errorf("marshalled = %s, want %s", withId, want)
	}

	withoutId, err := json.Marshal(Signal{Name: "claude", Cwd: "/work/proj"})
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	if want := `{"name":"claude","cwd":"/work/proj"}`; string(withoutId) != want {
		t.Errorf("marshalled = %s, want %s (an empty window id must be ABSENT, never \"\")", withoutId, want)
	}
}

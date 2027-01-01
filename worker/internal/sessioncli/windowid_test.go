package sessioncli

import (
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// CT-03 (CLI half): `kc` reads the window id ONCE — it lives on Deps — and hands the SAME value to
// BOTH emitting routes. The create is driven through `--new`; the open-existing through the picker's
// Reconnect tab, which is the only way to reach it.
func TestWindowIdReachesBothEmittingRoutes(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
		var attached []string
		d, _, _ := baseDeps(client, &attached, true)
		d.VSCodeWindowId = "win-a"
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.startWindowIds) != 1 || client.startWindowIds[0] != "win-a" {
			t.Errorf("Start window ids = %v, want [win-a]", client.startWindowIds)
		}
	})

	t.Run("open-existing", func(t *testing.T) {
		client := &fakeClient{
			listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
			cwds:            []string{"KubeCoder"},
			openDeliverable: true,
		}
		var attached []string
		// --ui opens on New; right switches to Reconnect and Enter opens the only session.
		d, _, _ := baseDeps(client, &attached, true, "right", "enter")
		d.VSCodeWindowId = "win-a"
		if code := Connect(d, ConnectUI); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.openCalls) != 1 || client.openCalls[0] != "claude" {
			t.Fatalf("OpenExisting names = %v, want [claude]", client.openCalls)
		}
		if len(client.openWindowIds) != 1 || client.openWindowIds[0] != "win-a" {
			t.Errorf("OpenExisting window ids = %v, want [win-a] — the SAME id the create route gets", client.openWindowIds)
		}
	})
}

// An unset environment yields an empty id on both routes — the ordinary plain-pod-shell case, which
// every subscriber accepts.
func TestUnsetWindowIdSendsEmptyOnBothRoutes(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
		var attached []string
		d, _, _ := baseDeps(client, &attached, true) // VSCodeWindowId left at its zero value
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.startWindowIds) != 1 || client.startWindowIds[0] != "" {
			t.Errorf("Start window ids = %v, want [\"\"]", client.startWindowIds)
		}
	})

	t.Run("open-existing", func(t *testing.T) {
		client := &fakeClient{
			listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
			openDeliverable: true,
		}
		var attached []string
		d, _, _ := baseDeps(client, &attached, true, "right", "enter")
		if code := Connect(d, ConnectUI); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.openWindowIds) != 1 || client.openWindowIds[0] != "" {
			t.Errorf("OpenExisting window ids = %v, want [\"\"]", client.openWindowIds)
		}
	})
}

// CT-27 (CLI half): routing-aware deliverability reaches the CLI. With a window id that no live
// window declared, the worker reports NOT deliverable, so `kc` takes its existing in-place-attach
// fallback and must NOT print the VS Code confirmation. This is the whole point of the change: the
// confirmation used to fire on a bare subscriber count.
func TestRoutingAwareNotDeliverableFallsBackToAttach(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: false}
	var attached []string
	d, out, _ := baseDeps(client, &attached, true)
	d.VSCodeWindowId = "win-a"
	if code := Connect(d, ConnectNew); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "claude-2" {
		t.Errorf("attached = %v, want [claude-2] (the in-place fallback)", attached)
	}
	if strings.Contains(out.String(), "Opening session") {
		t.Errorf("stdout = %q, must NOT confirm a VS Code open that no window will perform", out.String())
	}
}

// CT-30: the `--no-attach` line branches on the window id `kc` ITSELF sent.
//
//   - sent NONE: every subscriber accepts, so not-deliverable is certainly "nothing is listening".
//     The line says so outright.
//   - sent ONE: causes (1) "nothing subscribed" and (2) "subscribers present, none accepts" are
//     indistinguishable from here — which is exactly why cases (b) and (c) below feed the CLI the
//     same input and must produce the same line. The line must not assert that no window is
//     listening, and its remedy must not be "re-run from this terminal", whose environment still
//     carries the same stale id.
func TestNoAttachLineBranchesOnSentWindowId(t *testing.T) {
	run := func(t *testing.T, windowId string) string {
		t.Helper()
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: false}
		var attached []string
		d, out, _ := baseDeps(client, &attached, false)
		d.Transport = TransportNoAttach
		d.VSCodeWindowId = windowId
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(attached) != 0 {
			t.Fatalf("attached = %v, want none (--no-attach never falls back)", attached)
		}
		printed := out.String()
		if strings.Contains(printed, "Opening session") {
			t.Fatalf("stdout = %q, must NOT be the false `Opening…` line", printed)
		}
		if !strings.Contains(printed, `"claude-2"`) {
			t.Errorf("stdout = %q, want the session named", printed)
		}
		return printed
	}

	// (a) No window id sent, nothing subscribed. The only possible cause is that nothing is
	// listening, so saying so outright is exactly true.
	noId := run(t, "")
	if !strings.Contains(noId, "no VS Code window is listening") {
		t.Errorf("no-id line = %q, want the outright claim that nothing is listening (it is certain here)", noId)
	}
	if !strings.Contains(noId, "Re-run `kc session`") {
		t.Errorf("no-id line = %q, want the re-run remedy", noId)
	}

	// (b) A window id sent, with a VS Code window connected that declared a DIFFERENT one, and
	// (c) a window id sent with NOTHING subscribed. `kc` sees one bool for both, so both must land on
	// the same sent-id branch — that is what proves the key is what `kc` sent, not which cause fired.
	sentIdWithLiveWindow := run(t, "win-a")
	sentIdWithNothing := run(t, "win-a")
	if sentIdWithLiveWindow != sentIdWithNothing {
		t.Errorf("the two not-deliverable causes produced different lines (%q vs %q); `kc` cannot tell them apart, so it must not try",
			sentIdWithLiveWindow, sentIdWithNothing)
	}

	sentId := sentIdWithLiveWindow
	// It must not assert the thing it cannot know — a window IS listening under cause (2).
	if strings.Contains(sentId, "no VS Code window is listening") {
		t.Errorf("sent-id line = %q, must NOT claim no VS Code window is listening: one may be, having declined this signal", sentId)
	}
	// And the remedy must not be "re-run here" — this terminal still carries the same stale id, so
	// that reproduces the outcome verbatim.
	if strings.Contains(sentId, "Re-run `kc session` to open it.") {
		t.Errorf("sent-id line = %q, must NOT advise re-running from this same terminal (its environment still carries the stale id)", sentId)
	}
	if !strings.Contains(sentId, "kc session attach claude-2") {
		t.Errorf("sent-id line = %q, want a remedy that works under EITHER cause", sentId)
	}

	// The two branches must be genuinely different text — one line serving both is not a branch.
	if noId == sentId {
		t.Errorf("both branches printed the same line %q; the branch is not asserting anything", noId)
	}
}

// The no-terminal arm carries the same false claim and branches the same way: with a window id sent,
// it must not assert that nothing is listening. Its remedy (`kc session attach`) already works under
// either cause, so only the claim changes.
func TestNoTerminalLineBranchesOnSentWindowId(t *testing.T) {
	run := func(t *testing.T, windowId string) string {
		t.Helper()
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: false}
		var attached []string
		d, out, _ := baseDeps(client, &attached, false) // no TTY: nothing to attach in
		d.VSCodeWindowId = windowId
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(attached) != 0 {
			t.Fatalf("attached = %v, want none (there is no terminal to attach in)", attached)
		}
		return out.String()
	}

	noId := run(t, "")
	if !strings.Contains(noId, "no VS Code window is listening") || !strings.Contains(noId, "no terminal to attach in") {
		t.Errorf("no-id line = %q, want both halves of today's line (exactly true with no id sent)", noId)
	}

	sentId := run(t, "win-a")
	if strings.Contains(sentId, "no VS Code window is listening") {
		t.Errorf("sent-id line = %q, must NOT claim no VS Code window is listening", sentId)
	}
	if !strings.Contains(sentId, "no terminal to attach in") || !strings.Contains(sentId, "kc session attach claude-2") {
		t.Errorf("sent-id line = %q, want the no-terminal half and the attach remedy kept", sentId)
	}
	if noId == sentId {
		t.Errorf("both branches printed the same line %q; the branch is not asserting anything", noId)
	}
}

// CT-26 (CLI half): neither `--attach` arm emits, with a window id set. The create suppresses the
// emit at the worker; the open-existing never reaches the route at all.
func TestAttachArmsStayEmitFreeWithWindowId(t *testing.T) {
	t.Run("create suppresses the emit", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}}
		var attached []string
		d, out, _ := baseDeps(client, &attached, true)
		d.Transport = TransportAttach
		d.VSCodeWindowId = "win-a"
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.startSuppress) != 1 || !client.startSuppress[0] {
			t.Errorf("startSuppress = %v, want [true] — a window id must not un-suppress the emit", client.startSuppress)
		}
		if len(attached) != 1 || attached[0] != "claude-2" || strings.Contains(out.String(), "Opening session") {
			t.Errorf("attached=%v stdout=%q, want an in-place attach with no confirmation", attached, out.String())
		}
	})

	t.Run("open-existing never reaches the route", func(t *testing.T) {
		client := &fakeClient{
			listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
			openDeliverable: true,
		}
		var attached []string
		d, out, _ := baseDeps(client, &attached, true, "right", "enter")
		d.Transport = TransportAttach
		d.VSCodeWindowId = "win-a"
		if code := Connect(d, ConnectUI); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.openCalls) != 0 {
			t.Errorf("OpenExisting = %v, want none — --attach skips the signal entirely, window id or not", client.openCalls)
		}
		if len(attached) != 1 || attached[0] != "claude" || strings.Contains(out.String(), "Opening session") {
			t.Errorf("attached=%v stdout=%q, want an in-place attach with no confirmation", attached, out.String())
		}
	})
}

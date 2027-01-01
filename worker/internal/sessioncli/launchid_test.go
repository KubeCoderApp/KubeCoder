package sessioncli

import (
	"errors"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
)

// V09/V10: under --attach the emit happens IFF the invocation carries a launch id, on BOTH picker
// outcomes. The create arm posts suppressEmit=false with the id; the reconnect arm — which makes no
// daemon call at all without one — acquires the open-existing round trip and sends it there.
func TestAttachEmitsOnlyWithALaunchId(t *testing.T) {
	t.Run("create with a launch id emits", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
		var attached []string
		d, out, _ := baseDeps(client, &attached, true)
		d.Transport = TransportAttach
		d.VSCodeWindowId, d.VSCodeLaunchId = "win-a", "launch-1"
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.startSuppress) != 1 || client.startSuppress[0] {
			t.Errorf("startSuppress = %v, want [false] (a launch id turns the emit back on)", client.startSuppress)
		}
		if len(client.startLaunchIds) != 1 || client.startLaunchIds[0] != "launch-1" || client.startWindowIds[0] != "win-a" {
			t.Errorf("startLaunchIds=%v startWindowIds=%v, want [launch-1] and [win-a]", client.startLaunchIds, client.startWindowIds)
		}
		// V11: emitting does not change what --attach DOES — still an in-place attach, still no
		// confirmation line, and the deliverability the emit reported (true here) is never consulted.
		if len(attached) != 1 || attached[0] != "claude-2" {
			t.Errorf("attached = %v, want [claude-2]", attached)
		}
		if out.String() != "" {
			t.Errorf("stdout = %q, want nothing (--attach prints no confirmation, deliverable or not)", out.String())
		}
	})

	t.Run("create without one stays suppressed", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
		var attached []string
		d, _, _ := baseDeps(client, &attached, true)
		d.Transport = TransportAttach
		d.VSCodeWindowId = "win-a"
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.startSuppress) != 1 || !client.startSuppress[0] {
			t.Errorf("startSuppress = %v, want [true] (no launch id ⇒ today's suppressed create)", client.startSuppress)
		}
		if len(client.startLaunchIds) != 1 || client.startLaunchIds[0] != "" {
			t.Errorf("startLaunchIds = %v, want [\"\"]", client.startLaunchIds)
		}
	})

	t.Run("reconnect with a launch id emits", func(t *testing.T) {
		client := &fakeClient{
			listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
			cwds:            []string{"KubeCoder"},
			openDeliverable: true,
		}
		var attached []string
		// --ui opens on New; right switches to Reconnect and Enter opens the only session.
		d, out, _ := baseDeps(client, &attached, true, "right", "enter")
		d.Transport = TransportAttach
		d.VSCodeWindowId, d.VSCodeLaunchId = "win-a", "launch-1"
		if code := Connect(d, ConnectUI); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.openCalls) != 1 || client.openCalls[0] != "claude" {
			t.Fatalf("OpenExisting = %v, want [claude] (the round trip the reconnect arm acquires)", client.openCalls)
		}
		if client.openLaunchIds[0] != "launch-1" || client.openWindowIds[0] != "win-a" {
			t.Errorf("openLaunchIds=%v openWindowIds=%v, want [launch-1] and [win-a]", client.openLaunchIds, client.openWindowIds)
		}
		if len(attached) != 1 || attached[0] != "claude" || out.String() != "" {
			t.Errorf("attached=%v stdout=%q, want an in-place attach with no confirmation", attached, out.String())
		}
	})

	t.Run("reconnect without one makes no daemon call", func(t *testing.T) {
		client := &fakeClient{
			listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
			cwds:            []string{"KubeCoder"},
			openDeliverable: true,
		}
		var attached []string
		d, _, _ := baseDeps(client, &attached, true, "right", "enter")
		d.Transport = TransportAttach
		d.VSCodeWindowId = "win-a"
		if code := Connect(d, ConnectUI); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.openCalls) != 0 {
			t.Errorf("OpenExisting = %v, want none (no launch id ⇒ the reconnect arm still calls nothing)", client.openCalls)
		}
		if len(attached) != 1 || attached[0] != "claude" {
			t.Errorf("attached = %v, want [claude]", attached)
		}
	})
}

// V07: the reconnect arm's advisory emit rides the SHORT-deadline client, so a daemon that answers
// List and then hangs on /open cannot hold the attach for the 10 s bound. The two fakes stand in for
// the two clients over one daemon: the emit lands on EmitClient, and Client — which still serves the
// picker's List — sees no OpenExisting at all.
func TestReconnectEmitRidesTheShortDeadlineClient(t *testing.T) {
	client := &fakeClient{
		listResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
		cwds:     []string{"KubeCoder"},
	}
	emit := &fakeClient{openDeliverable: true}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "right", "enter")
	d.EmitClient = emit
	d.Transport = TransportAttach
	d.VSCodeWindowId, d.VSCodeLaunchId = "win-a", "launch-1"
	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(emit.openCalls) != 1 || emit.openCalls[0] != "claude" || emit.openLaunchIds[0] != "launch-1" {
		t.Errorf("emit client OpenExisting = %v (launch ids %v), want [claude] carrying launch-1", emit.openCalls, emit.openLaunchIds)
	}
	if len(client.openCalls) != 0 {
		t.Errorf("10 s client OpenExisting = %v, want none — the advisory emit must not ride it", client.openCalls)
	}
	if len(attached) != 1 || attached[0] != "claude" {
		t.Errorf("attached = %v, want [claude]", attached)
	}
}

// V08, the converse: the auto/--no-attach open-existing is NOT advisory — its deliverability picks
// the transport and its error is a loud exit — so it keeps the 10 s client and never takes the
// fail-fast one.
func TestAutoOpenExistingKeepsTheDefaultClient(t *testing.T) {
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
		cwds:            []string{"KubeCoder"},
		openDeliverable: true,
	}
	emit := &fakeClient{}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "right", "enter")
	d.EmitClient = emit
	d.VSCodeWindowId, d.VSCodeLaunchId = "win-a", "launch-1"
	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "claude" {
		t.Errorf("10 s client OpenExisting = %v, want [claude]", client.openCalls)
	}
	if len(emit.openCalls) != 0 {
		t.Errorf("emit client OpenExisting = %v, want none — this route's answer is load-bearing", emit.openCalls)
	}
}

// V15a: the reconnect arm's emit is BEST-EFFORT. Its round trip is newly acquired here and can fail
// — a stale Reconnect row is ErrNotFound, an unresponsive daemon a transport error — and neither may
// turn an attach that succeeds today into a failure. The cost of a failed emit is that the extension
// does not learn this session's name, which is exactly today's behaviour.
func TestReconnectEmitFailureStillAttaches(t *testing.T) {
	for name, openErr := range map[string]error{
		"unknown session (a stale Reconnect row)": localclient.ErrNotFound,
		"the daemon does not answer":              errors.New("connection refused"),
	} {
		t.Run(name, func(t *testing.T) {
			client := &fakeClient{
				listResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
				cwds:     []string{"KubeCoder"},
				openErr:  openErr,
			}
			var attached []string
			d, out, errb := baseDeps(client, &attached, true, "right", "enter")
			d.Transport = TransportAttach
			d.VSCodeWindowId, d.VSCodeLaunchId = "win-a", "launch-1"
			if code := Connect(d, ConnectUI); code != 0 {
				t.Fatalf("exit = %d, want 0 — a failed emit must never fail the attach", code)
			}
			if len(attached) != 1 || attached[0] != "claude" {
				t.Errorf("attached = %v, want [claude] (the attach proceeds regardless)", attached)
			}
			if out.String() != "" || errb.String() != "" {
				t.Errorf("stdout=%q stderr=%q, want nothing — a failed emit is invisible", out.String(), errb.String())
			}
		})
	}
}

// The launch id reaches whichever emitting route the invocation takes, not just the --attach ones:
// it is read once and threaded, exactly like the window id beside it.
func TestLaunchIdRidesTheAutoRoutes(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
		var attached []string
		d, _, _ := baseDeps(client, &attached, false)
		d.VSCodeLaunchId = "launch-1"
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.startLaunchIds) != 1 || client.startLaunchIds[0] != "launch-1" {
			t.Errorf("startLaunchIds = %v, want [launch-1]", client.startLaunchIds)
		}
	})

	t.Run("open-existing", func(t *testing.T) {
		client := &fakeClient{
			listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
			cwds:            []string{"KubeCoder"},
			openDeliverable: true,
		}
		var attached []string
		d, _, _ := baseDeps(client, &attached, true, "right", "enter")
		d.VSCodeLaunchId = "launch-1"
		if code := Connect(d, ConnectUI); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.openLaunchIds) != 1 || client.openLaunchIds[0] != "launch-1" {
			t.Errorf("openLaunchIds = %v, want [launch-1]", client.openLaunchIds)
		}
	})
}

// The launch id is read ONCE per invocation, in the production constructor, on the window id's
// precedent — so every mode takes it off Deps and never touches the process environment.
func TestNewDepsReadsLaunchIdEnvVar(t *testing.T) {
	t.Setenv(launchIdEnvVar, "launch-1")
	if got := NewDeps(TransportAttach).VSCodeLaunchId; got != "launch-1" {
		t.Errorf("VSCodeLaunchId = %q, want launch-1 (read from %s)", got, launchIdEnvVar)
	}
	if got := NewConnectDeps(TransportAttach, "", false, true).VSCodeLaunchId; got != "launch-1" {
		t.Errorf("NewConnectDeps VSCodeLaunchId = %q, want launch-1", got)
	}
}

// An UNSET variable is the normal case, not an error: every invocation the extension did not launch
// yields an empty id, which leaves `--attach` emitting nothing at all.
func TestNewDepsLaunchIdUnsetIsEmpty(t *testing.T) {
	t.Setenv(launchIdEnvVar, "")
	if got := NewDeps(TransportAttach).VSCodeLaunchId; got != "" {
		t.Errorf("VSCodeLaunchId = %q, want empty when %s is unset", got, launchIdEnvVar)
	}
}

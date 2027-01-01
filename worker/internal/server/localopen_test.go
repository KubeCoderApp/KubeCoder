package server_test

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/notify"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/opensession"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// openRuntime builds a runtime over the localhost mux backed by the given Sessions fake and a real
// opensession.Hub (so a Forward fans out to the SSE subscriber the handler registers). Returns the
// runtime + the hub for the test to Forward / inspect.
func openRuntime(sessions *internaltest.FakeSessions) (*runtime.Runtime, *opensession.Hub) {
	hub := opensession.New()
	rt := internaltest.MakeRuntimeWithHubs(internaltest.SettingsOpts{}, sessions, internaltest.NewFakeNotifier(), hub)
	return rt, hub
}

// waitForOpenSubscribers blocks until the open-session hub reaches the wanted subscriber count.
func waitForOpenSubscribers(t *testing.T, hub *opensession.Hub, want int) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if hub.SubscriberCount() == want {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("open-session subscriber count did not reach %d (is %d)", want, hub.SubscriberCount())
}

// connectOpenStream dials the open-session SSE route against a running server and asserts the stream
// headers; the caller cancels ctx + closes resp.Body to disconnect.
func connectOpenStream(t *testing.T, baseURL string, ctx context.Context) *http.Response {
	t.Helper()
	req, err := http.NewRequestWithContext(ctx, "GET", baseURL+"/local/sessions/events", nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("connect open-session SSE: %v", err)
	}
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	if ct := resp.Header.Get("Content-Type"); ct != "text/event-stream" {
		t.Errorf("content-type = %q, want text/event-stream", ct)
	}
	return resp
}

// TS-02-01: GET /local/sessions/events streams an open-session signal as one bare
// `data: {"name":"…","cwd":"…"}` frame with EXACTLY those field names, on an unauthenticated request.
func TestLocalEventsStreamsOpenSignalFrame(t *testing.T) {
	rt, hub := openRuntime(&internaltest.FakeSessions{})
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp := connectOpenStream(t, srv.URL, ctx) // no Authorization header set
	defer resp.Body.Close()

	waitForOpenSubscribers(t, hub, 1)
	hub.Forward(opensession.Signal{Name: "claude-2", Cwd: "/work/proj"})

	frame := readDataFrame(t, resp.Body)
	// Assert the EXACT field names by decoding into a struct with name/cwd tags.
	var got struct {
		Name string `json:"name"`
		Cwd  string `json:"cwd"`
	}
	if err := json.Unmarshal([]byte(frame), &got); err != nil {
		t.Fatalf("decode open-session frame %q: %v", frame, err)
	}
	if got.Name != "claude-2" || got.Cwd != "/work/proj" {
		t.Errorf("frame decoded to %+v, want {claude-2,/work/proj}", got)
	}
}

// TS-02-02: the SSE route is mounted ONLY on the localhost mux — a request against the surface-③
// mux (server.New) is 404 (the bind is the boundary, WK-01).
func TestEventsRouteAbsentOnSurface3(t *testing.T) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true}, &internaltest.FakeSessions{})
	rt = readyWith(rt)
	rec := do(t, server.New(rt), "GET", "/local/sessions/events", authToken)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("/local/sessions/events on surface-③ mux = %d, want 404 (not mounted)", rec.Code)
	}
}

// TS-02-03: on client disconnect (request ctx cancelled) the handler unsubscribes (count -> 0).
func TestLocalEventsUnsubscribesOnDisconnect(t *testing.T) {
	rt, hub := openRuntime(&internaltest.FakeSessions{})
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	resp := connectOpenStream(t, srv.URL, ctx)

	waitForOpenSubscribers(t, hub, 1)
	cancel()
	resp.Body.Close()
	waitForOpenSubscribers(t, hub, 0)
}

// TS-02-02 (WK-01): a worker shutdown broadcast (hub.Shutdown) ends the parked open-events handler
// and it unsubscribes (SubscriberCount -> 0), WITHOUT the client disconnecting — parity with
// /notifications' drain.
func TestLocalEventsDrainsOnShutdown(t *testing.T) {
	rt, hub := openRuntime(&internaltest.FakeSessions{})
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel() // the client stays connected; the drain is what ends the handler
	resp := connectOpenStream(t, srv.URL, ctx)
	defer resp.Body.Close()

	waitForOpenSubscribers(t, hub, 1)
	hub.Shutdown()
	waitForOpenSubscribers(t, hub, 0)
}

// TS-02-04: the SSE route answers with NO Authorization header (the bind is the boundary, D071).
func TestLocalEventsUnauthenticated(t *testing.T) {
	rt, _ := openRuntime(&internaltest.FakeSessions{})
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp := connectOpenStream(t, srv.URL, ctx) // no token -> still 200
	resp.Body.Close()
}

// TS-03-01 (WK-05): a controller AgentNotificationForward on the notify hub reaches a /notifications
// subscriber but NEVER an open-session subscriber.
func TestNotificationForwardNeverReachesOpenSubscriber(t *testing.T) {
	notifyHub := notify.New()
	openHub := opensession.New()
	rt := internaltest.MakeRuntimeWithHubs(defaultOpts(), &internaltest.FakeSessions{}, notifyHub, openHub)
	rt = readyWith(rt)

	openSub := openHub.Subscribe("")
	defer openHub.Unsubscribe(openSub)
	notifySub := notifyHub.Subscribe()
	defer notifyHub.Unsubscribe(notifySub)

	msg := "hi"
	notifyHub.Forward(contracts.AgentNotificationForward{Kind: contracts.NotificationKindNotification, Message: &msg})

	// The /notifications subscriber receives it.
	select {
	case <-notifySub:
	case <-time.After(time.Second):
		t.Fatal("the /notifications subscriber received nothing")
	}
	// The open-session subscriber NEVER does.
	select {
	case s := <-openSub:
		t.Fatalf("open-session subscriber received %+v from a /notifications forward (WK-05 isolation breached)", s)
	case <-time.After(100 * time.Millisecond):
	}
}

// TS-03-02 (WK-05): an open-session Signal on the open hub reaches an open-session subscriber but
// NEVER a /notifications subscriber.
func TestOpenSignalNeverReachesNotificationSubscriber(t *testing.T) {
	notifyHub := notify.New()
	openHub := opensession.New()
	rt := internaltest.MakeRuntimeWithHubs(defaultOpts(), &internaltest.FakeSessions{}, notifyHub, openHub)
	rt = readyWith(rt)

	openSub := openHub.Subscribe("")
	defer openHub.Unsubscribe(openSub)
	notifySub := notifyHub.Subscribe()
	defer notifyHub.Unsubscribe(notifySub)

	openHub.Forward(opensession.Signal{Name: "claude", Cwd: "/work/proj"})

	// The open-session subscriber receives it.
	select {
	case s := <-openSub:
		if s.Name != "claude" {
			t.Errorf("open-session subscriber got %+v, want claude", s)
		}
	case <-time.After(time.Second):
		t.Fatal("the open-session subscriber received nothing")
	}
	// The /notifications subscriber NEVER does.
	select {
	case f := <-notifySub:
		t.Fatalf("/notifications subscriber received %+v from an open-session forward (WK-05 isolation breached)", f)
	case <-time.After(100 * time.Millisecond):
	}
}

// TS-04-01: POST /local/sessions/{name}/open with a known session + connected subscriber -> 200,
// the manager emits and reports deliverable=true.
func TestOpenExistingEmitsAndReportsDeliverable(t *testing.T) {
	fake := &internaltest.FakeSessions{OpenDeliverable: true}
	rec := do(t, localHandler(fake), "POST", "/local/sessions/claude-2/open", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp localclient.OpenResponse
	decode(t, rec, &resp)
	if !resp.Deliverable {
		t.Errorf("deliverable = false, want true")
	}
	if len(fake.OpenCalls) != 1 || fake.OpenCalls[0] != "claude-2" {
		t.Errorf("OpenExisting calls = %v, want [claude-2]", fake.OpenCalls)
	}
}

// TS-04-02: a known session + NO subscriber -> 200, deliverable=false.
func TestOpenExistingNoSubscriberNotDeliverable(t *testing.T) {
	fake := &internaltest.FakeSessions{OpenDeliverable: false}
	rec := do(t, localHandler(fake), "POST", "/local/sessions/claude/open", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp localclient.OpenResponse
	decode(t, rec, &resp)
	if resp.Deliverable {
		t.Errorf("deliverable = true, want false (no subscriber)")
	}
}

// TS-04-03: an unknown name -> 404 not-found problem+json and NO emit (the manager returns the
// unknown-session sentinel before emitting).
func TestOpenExistingUnknownName404NoEmit(t *testing.T) {
	fake := &internaltest.FakeSessions{OpenErr: session.ErrUnknownSession}
	rec := do(t, localHandler(fake), "POST", "/local/sessions/nope/open", "")
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "not-found" {
		t.Errorf("problem type = %q, want not-found", prob.Type)
	}
	// The fake records the call but returns the sentinel; the handler emits nothing of its own — the
	// no-emit guarantee lives in Manager.OpenExisting (proven at TS-04 manager level). Here we assert
	// the 404 mapping mirrors GET /local/sessions/{name}.
	if len(fake.OpenCalls) != 1 {
		t.Errorf("OpenExisting calls = %v, want exactly one (the lookup happened)", fake.OpenCalls)
	}
}

// TS-04-04: the open-existing route is localhost-only — a request against the surface-③ mux is 404.
func TestOpenExistingRouteAbsentOnSurface3(t *testing.T) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true}, &internaltest.FakeSessions{})
	rt = readyWith(rt)
	rec := do(t, server.New(rt), "POST", "/local/sessions/claude/open", authToken)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("/local/sessions/{name}/open on surface-③ mux = %d, want 404 (not mounted)", rec.Code)
	}
}

// TS-05-01: POST /local/sessions with a connected subscriber -> 200, deliverable=true in the
// worker-local StartResponse.
func TestLocalCreateEmitsAndReportsDeliverable(t *testing.T) {
	fake := &internaltest.FakeSessions{
		OpResult:         contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning},
		StartDeliverable: true,
	}
	rec := do(t, localHandler(fake), "POST", "/local/sessions", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp localclient.StartResponse
	decode(t, rec, &resp)
	if resp.Name != "claude" || resp.State != contracts.SessionStateRunning {
		t.Errorf("result = %+v, want claude/running", resp.SessionOpResult)
	}
	if !resp.Deliverable {
		t.Errorf("deliverable = false, want true")
	}
}

// TS-05-02: POST /local/sessions with NO subscriber -> 200, deliverable=false.
func TestLocalCreateNoSubscriberNotDeliverable(t *testing.T) {
	fake := &internaltest.FakeSessions{
		OpResult:         contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning},
		StartDeliverable: false,
	}
	rec := do(t, localHandler(fake), "POST", "/local/sessions", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp localclient.StartResponse
	decode(t, rec, &resp)
	if resp.Deliverable {
		t.Errorf("deliverable = true, want false (no subscriber)")
	}
}

// TS-05-03: a non-surviving launch -> 500 and NO signal (the create handler returns 500 before any
// emit; the manager-level no-emit-on-failure is proven at TS-07-04).
func TestLocalCreateFailureNoEmit(t *testing.T) {
	fake := &internaltest.FakeSessions{StartErr: errFake}
	rec := do(t, localHandler(fake), "POST", "/local/sessions", "")
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("status = %d, want 500", rec.Code)
	}
}

// errFake is a scripted non-survival error for the create-failure path.
var errFake = errFakeT("did not survive")

type errFakeT string

func (e errFakeT) Error() string { return string(e) }

// TS-05-03 (suppress wiring): a suppressEmit body threads through to the manager fake.
func TestLocalCreateThreadsSuppressEmit(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning}}
	rec := doBody(t, localHandler(fake), "POST", "/local/sessions", `{"cwd":"/work/x","suppressEmit":true}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.StartSuppress) != 1 || !fake.StartSuppress[0] {
		t.Errorf("StartSuppress = %v, want [true]", fake.StartSuppress)
	}
}

// TS-06-01 (WK-07): the surface-③ POST /sessions body is a PURE contracts.SessionOpResult — no
// `deliverable` key leaks to the controller.
func TestSurface3CreateResultPureNoDeliverable(t *testing.T) {
	fake := &internaltest.FakeSessions{
		OpResult:         contracts.SessionOpResult{Name: "claude", SessionId: "id", State: contracts.SessionStateRunning},
		StartDeliverable: true, // even with a deliverable signal, the wire body must NOT carry it
	}
	rt := readyWith(internaltest.MakeRuntimeWith(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true}, fake))
	rec := do(t, server.New(rt), "POST", "/sessions", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	// Decode into a free map and assert there is NO deliverable key (and the SessionOpResult fields
	// are present).
	var raw map[string]any
	decode(t, rec, &raw)
	if _, leaked := raw["deliverable"]; leaked {
		t.Errorf("surface-③ POST /sessions body leaked a `deliverable` key: %v", raw)
	}
	if raw["name"] != "claude" || raw["state"] != "running" {
		t.Errorf("surface-③ body = %v, want a pure SessionOpResult (name/state)", raw)
	}
}

package server_test

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/opensession"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// CT-03 (route half): POST /local/sessions carries the originating window id through to the manager
// seam alongside the cwd it already carried.
func TestLocalCreateForwardsWindowId(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude"}}
	rec := doBody(t, localHandler(fake), "POST", "/local/sessions", `{"cwd":"/work/proj","windowId":"win-a"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.StartWindowIds) != 1 || fake.StartWindowIds[0] != "win-a" {
		t.Errorf("Start window ids = %v, want [win-a]", fake.StartWindowIds)
	}
	if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "/work/proj" {
		t.Errorf("Start cwds = %v, want [/work/proj] (the window id must not displace the cwd)", fake.StartCwds)
	}
}

// CT-26: POST /local/sessions/{name}/open gains a body carrying the window id — the NAME stays in
// the path, and both reach the manager seam.
func TestOpenExistingForwardsWindowId(t *testing.T) {
	fake := &internaltest.FakeSessions{OpenDeliverable: true}
	rec := doBody(t, localHandler(fake), "POST", "/local/sessions/claude-2/open", `{"windowId":"win-a"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.OpenCalls) != 1 || fake.OpenCalls[0] != "claude-2" {
		t.Errorf("OpenExisting names = %v, want [claude-2] (the name stays in the PATH)", fake.OpenCalls)
	}
	if len(fake.OpenWindowIds) != 1 || fake.OpenWindowIds[0] != "win-a" {
		t.Errorf("OpenExisting window ids = %v, want [win-a]", fake.OpenWindowIds)
	}
}

// CT-26: both routes decode FORGIVINGLY — an absent, empty, malformed or extra-field body degrades
// to an empty window id and still succeeds, never a 4xx. The open route's decode is brand new, so it
// needs its own cases; the create route's rule must not have regressed.
func TestLocalRoutesDecodeWindowIdForgivingly(t *testing.T) {
	bodies := map[string]string{
		"absent body":            "",
		"empty object":           `{}`,
		"malformed json":         `{"windowId":`,
		"not an object at all":   `["nope"]`,
		"wrong type for the id":  `{"windowId":42}`,
		"unknown extra field":    `{"windowId":"","somethingElse":true}`,
		"explicit empty id":      `{"windowId":""}`,
		"trailing garbage after": `{"windowId":"win-a"} trailing`,
	}
	for name, body := range bodies {
		t.Run("create/"+name, func(t *testing.T) {
			fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude"}}
			rec := doBody(t, localHandler(fake), "POST", "/local/sessions", body)
			if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200 (the localhost surface never 4xxs its trusted in-pod client)", rec.Code)
			}
			if len(fake.StartWindowIds) != 1 {
				t.Fatalf("Start window ids = %v, want exactly one call", fake.StartWindowIds)
			}
		})
		t.Run("open/"+name, func(t *testing.T) {
			fake := &internaltest.FakeSessions{OpenDeliverable: false}
			rec := doBody(t, localHandler(fake), "POST", "/local/sessions/claude/open", body)
			if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200 (a malformed body must still OPEN the session)", rec.Code)
			}
			if len(fake.OpenCalls) != 1 || fake.OpenCalls[0] != "claude" {
				t.Fatalf("OpenExisting names = %v, want [claude]", fake.OpenCalls)
			}
		})
	}

	// The malformed cases in particular must reach the seam with an EMPTY id — never a partial or
	// invented one — because an empty id is what preserves open-in-every-window.
	fake := &internaltest.FakeSessions{}
	doBody(t, localHandler(fake), "POST", "/local/sessions/claude/open", `{"windowId":`)
	if len(fake.OpenWindowIds) != 1 || fake.OpenWindowIds[0] != "" {
		t.Errorf("OpenExisting window ids = %v, want [\"\"] after a malformed body", fake.OpenWindowIds)
	}
}

// CT-26: adding a body must not turn a NAME error into a body error — an unknown name is still a 404
// not-found, with a window id and without one, and the handler emits nothing of its own.
func TestOpenExistingUnknownName404WithWindowId(t *testing.T) {
	for name, body := range map[string]string{
		"with a window id":    `{"windowId":"win-a"}`,
		"without a window id": `{}`,
		"with no body at all": "",
	} {
		t.Run(name, func(t *testing.T) {
			fake := &internaltest.FakeSessions{OpenErr: session.ErrUnknownSession}
			rec := doBody(t, localHandler(fake), "POST", "/local/sessions/nope/open", body)
			if rec.Code != http.StatusNotFound {
				t.Fatalf("status = %d, want 404", rec.Code)
			}
			var prob contracts.Problem
			decode(t, rec, &prob)
			if prob.Type != "not-found" {
				t.Errorf("problem type = %q, want not-found (a name error, not a body error)", prob.Type)
			}
		})
	}
}

// CT-05: the bot / surface-③ path is untouched — POST /sessions still calls Sessions.Start with NO
// window id (the bot has no window ⇒ open in every window) and still writes a PURE
// contracts.SessionOpResult with no windowId and no deliverable on it.
func TestSurface3StartPassesNoWindowId(t *testing.T) {
	fake := &internaltest.FakeSessions{
		OpResult:         contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning},
		StartDeliverable: true,
	}
	rt := readyWith(internaltest.MakeRuntimeWith(defaultOpts(), fake))
	rec := doBodyToken(t, server.New(rt), "POST", "/sessions", authToken, `{"cwd":"/work/proj"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.StartWindowIds) != 1 || fake.StartWindowIds[0] != "" {
		t.Errorf("Start window ids = %v, want [\"\"] (the bot has no VS Code window)", fake.StartWindowIds)
	}

	var body map[string]any
	decode(t, rec, &body)
	for _, forbidden := range []string{"windowId", "deliverable"} {
		if _, present := body[forbidden]; present {
			t.Errorf("surface-③ POST /sessions response carries %q (%v); it must stay a pure SessionOpResult", forbidden, body)
		}
	}
}

// CT-03 (SSE half): the frame carries windowId alongside name and cwd when the signal has one.
func TestLocalEventsFrameCarriesWindowId(t *testing.T) {
	rt, hub := openRuntime(&internaltest.FakeSessions{})
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp := connectOpenStream(t, srv.URL, ctx)
	defer resp.Body.Close()

	waitForOpenSubscribers(t, hub, 1)
	hub.Forward(opensession.Signal{Name: "claude-2", Cwd: "/work/proj", WindowId: "win-a"})

	frame := readDataFrame(t, resp.Body)
	var got struct {
		Name     string `json:"name"`
		Cwd      string `json:"cwd"`
		WindowId string `json:"windowId"`
	}
	if err := json.Unmarshal([]byte(frame), &got); err != nil {
		t.Fatalf("decode open-session frame %q: %v", frame, err)
	}
	if got.Name != "claude-2" || got.Cwd != "/work/proj" || got.WindowId != "win-a" {
		t.Errorf("frame decoded to %+v, want {claude-2,/work/proj,win-a}", got)
	}
}

// A signal with NO window id frames byte-identically to the pre-window-id shape — the field is
// ABSENT, not an empty string a consumer could mistake for a real window.
func TestLocalEventsFrameOmitsEmptyWindowId(t *testing.T) {
	rt, hub := openRuntime(&internaltest.FakeSessions{})
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp := connectOpenStream(t, srv.URL, ctx)
	defer resp.Body.Close()

	waitForOpenSubscribers(t, hub, 1)
	hub.Forward(opensession.Signal{Name: "claude-2", Cwd: "/work/proj"})

	frame := readDataFrame(t, resp.Body)
	if want := `{"name":"claude-2","cwd":"/work/proj"}`; frame != want {
		t.Errorf("frame = %s, want %s (the window id must be ABSENT, byte-identical to the old frame)", frame, want)
	}
	if strings.Contains(frame, "windowId") {
		t.Errorf("frame = %s, must not mention windowId at all", frame)
	}
}

// CT-27 (SSE half): the subscriber's declaration is read from the ?windowId= query parameter, and it
// is what the emit-time deliverability read counts against.
func TestLocalEventsReadsWindowIdDeclaration(t *testing.T) {
	rt, hub := openRuntime(&internaltest.FakeSessions{})
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "GET", srv.URL+"/local/sessions/events?windowId=win-a", nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("connect open-session SSE: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	waitForOpenSubscribers(t, hub, 1)

	if got := hub.DeliverableCount(opensession.Signal{Name: "claude", WindowId: "win-a"}); got != 1 {
		t.Errorf("DeliverableCount(win-a) = %d, want 1 (the declaration was read from the query)", got)
	}
	if got := hub.DeliverableCount(opensession.Signal{Name: "claude", WindowId: "win-b"}); got != 0 {
		t.Errorf("DeliverableCount(win-b) = %d, want 0 (this subscriber declared win-a)", got)
	}
	if got := hub.DeliverableCount(opensession.Signal{Name: "claude"}); got != 1 {
		t.Errorf("DeliverableCount(unscoped) = %d, want 1 (a signal with no window id is accepted by all)", got)
	}
}

// A subscription that declares NOTHING — or whose declaration is unparseable — is never rejected and
// still receives every signal, whatever window each names. Refusing such a subscription would be a
// total regression of session restore.
func TestLocalEventsUndeclaredSubscriberReceivesEverything(t *testing.T) {
	for name, query := range map[string]string{
		"no query at all":     "",
		"empty declaration":   "?windowId=",
		"valueless parameter": "?windowId",
		"unparseable query":   "?%zz&windowId=",
	} {
		t.Run(name, func(t *testing.T) {
			rt, hub := openRuntime(&internaltest.FakeSessions{})
			srv := httptest.NewServer(server.NewLocal(rt))
			defer srv.Close()

			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			req, err := http.NewRequestWithContext(ctx, "GET", srv.URL+"/local/sessions/events"+query, nil)
			if err != nil {
				t.Fatal(err)
			}
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatalf("connect open-session SSE: %v", err)
			}
			defer resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status = %d, want 200 — a subscription must NEVER be refused over its declaration", resp.StatusCode)
			}
			waitForOpenSubscribers(t, hub, 1)

			// Declared nothing ⇒ accepts everything, and receives it.
			if got := hub.DeliverableCount(opensession.Signal{Name: "claude", WindowId: "win-a"}); got != 1 {
				t.Errorf("DeliverableCount = %d, want 1 (an undeclared subscriber accepts every signal)", got)
			}
			hub.Forward(opensession.Signal{Name: "claude", Cwd: "/work/proj", WindowId: "win-a"})
			if frame := readDataFrame(t, resp.Body); !strings.Contains(frame, `"name":"claude"`) {
				t.Errorf("frame = %s, want the signal delivered to the undeclared subscriber", frame)
			}
		})
	}
}

// The response side is unchanged: OpenResponse still carries deliverability and NOTHING else — no
// cause field, no echoed window id. `kc` distinguishes what it can from the id it itself sent.
func TestOpenResponseCarriesOnlyDeliverability(t *testing.T) {
	fake := &internaltest.FakeSessions{OpenDeliverable: true}
	rec := doBody(t, localHandler(fake), "POST", "/local/sessions/claude/open", `{"windowId":"win-a"}`)
	var body map[string]any
	decode(t, rec, &body)
	if len(body) != 1 {
		t.Fatalf("OpenResponse = %v, want exactly {deliverable}", body)
	}
	if body["deliverable"] != true {
		t.Errorf("OpenResponse = %v, want deliverable=true", body)
	}
	var typed localclient.OpenResponse
	decode(t, rec, &typed)
	if !typed.Deliverable {
		t.Errorf("typed OpenResponse = %+v, want deliverable=true", typed)
	}
}

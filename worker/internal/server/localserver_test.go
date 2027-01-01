package server_test

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

func strptr(s string) *string { return &s }

// localHandler builds the localhost handler (server.NewLocal) over a runtime with the given
// Sessions fake. No token is ever configured/sent — the localhost surface is unauthenticated.
func localHandler(sessions *internaltest.FakeSessions) http.Handler {
	return server.NewLocal(internaltest.MakeRuntimeWith(internaltest.SettingsOpts{}, sessions))
}

// TS-01-01: GET /local/sessions -> 200 + SessionListResponse; every view's required title reaches
// the wire verbatim (a transcript-derived one and a name-fallback one alike — the route adds no
// second fallback); state is a live state; no Authorization header.
func TestLocalListCarriesTitle(t *testing.T) {
	now := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	fake := &internaltest.FakeSessions{ListLocalReport: contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "claude-2", State: contracts.SessionStateRunning, Cwd: "proj", LastActivityAt: now, Title: "recent work"},
		{Name: "claude", State: contracts.SessionStateStopped, Cwd: "proj", LastActivityAt: now, Title: "claude"},
	}}}
	rec := do(t, localHandler(fake), "GET", "/local/sessions", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp contracts.SessionListResponse
	decode(t, rec, &resp)
	if len(resp.Sessions) != 2 {
		t.Fatalf("len = %d, want 2", len(resp.Sessions))
	}
	if resp.Sessions[0].Title != "recent work" {
		t.Errorf("first title = %q, want \"recent work\"", resp.Sessions[0].Title)
	}
	if resp.Sessions[1].Title != "claude" {
		t.Errorf("second title = %q, want the daemon-derived name fallback \"claude\"", resp.Sessions[1].Title)
	}
	// The raw JSON must never carry was-running.
	body := rec.Body.String()
	if strings.Contains(body, "was-running") {
		t.Errorf("body leaks was-running: %s", body)
	}
	for _, v := range resp.Sessions {
		if v.State != contracts.SessionStateRunning && v.State != contracts.SessionStateStopped {
			t.Errorf("%s state %q is not a live state", v.Name, v.State)
		}
	}
}

// TS-01-02: empty list -> an empty session list (the omitempty contract projection serialises
// the empty slice compactly; it decodes to zero sessions — D067 parse-compatibility, not
// byte-identity, mirroring the surface-③ empty-list assertion).
func TestLocalListEmpty(t *testing.T) {
	fake := &internaltest.FakeSessions{ListLocalReport: contracts.SessionListResponse{Sessions: []contracts.SessionView{}}}
	rec := do(t, localHandler(fake), "GET", "/local/sessions", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp contracts.SessionListResponse
	decode(t, rec, &resp)
	if len(resp.Sessions) != 0 {
		t.Fatalf("sessions = %d, want 0", len(resp.Sessions))
	}
}

// TS-03-01 (slice 087): GET /local/sessions is the UNIFIED cross-kind list — both kinds reach the
// wire, each carrying its own `mode` and its required `title`. The MERGE is unit-tested against a
// real drive.Coordinator (internal/drive); this drives the ROUTE through the built handler, and the
// deliberately-different ListResp proves it reads the localhost cross-kind list (Drive.ListLocal),
// never the surface-③ one.
func TestLocalListUnifiedBothKinds(t *testing.T) {
	now := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{}, &internaltest.FakeSessions{})
	rt.Drive = &internaltest.FakeDrive{
		ListLocalResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
			{Name: "claude-2", State: contracts.SessionStateRunning, Mode: contracts.SessionModeHeadless, Cwd: "proj", LastActivityAt: now, Title: "claude-2"},
			{Name: "claude", State: contracts.SessionStateRunning, Mode: contracts.SessionModeInteractive, Cwd: "proj", LastActivityAt: now.Add(-time.Hour), Title: "recent work"},
		}},
		ListResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
			{Name: "surface3-only", State: contracts.SessionStateRunning, Mode: contracts.SessionModeInteractive, Cwd: "proj"},
		}},
	}
	rec := do(t, server.NewLocal(rt), "GET", "/local/sessions", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp contracts.SessionListResponse
	decode(t, rec, &resp)
	if len(resp.Sessions) != 2 {
		t.Fatalf("len = %d, want 2 (one headless + one interactive)", len(resp.Sessions))
	}

	byName := map[string]contracts.SessionView{}
	for _, v := range resp.Sessions {
		byName[v.Name] = v
	}
	// Both kinds reach the wire, each carrying its own mode — the discriminator every reader branches
	// on (the picker's exclusion, the extension's restore filter).
	if got := byName["claude-2"].Mode; got != contracts.SessionModeHeadless {
		t.Errorf("claude-2 mode = %q, want headless", got)
	}
	if got := byName["claude"].Mode; got != contracts.SessionModeInteractive {
		t.Errorf("claude mode = %q, want interactive", got)
	}
	// BOTH kinds carry the required title — the localhost list has no title-less view.
	if got := byName["claude"].Title; got != "recent work" {
		t.Errorf("claude title = %q, want \"recent work\"", got)
	}
	if got := byName["claude-2"].Title; got != "claude-2" {
		t.Errorf("claude-2 title = %q, want \"claude-2\"", got)
	}
	// The route reads the localhost list, not the surface-③ one.
	if _, ok := byName["surface3-only"]; ok {
		t.Errorf("body carries the surface-③ list's session; GET /local/sessions must read Drive.ListLocal")
	}
	// `mode` is a required, always-projected value — never dropped by omitempty on either kind.
	body := rec.Body.String()
	if !strings.Contains(body, `"mode":"headless"`) || !strings.Contains(body, `"mode":"interactive"`) {
		t.Errorf("body %s must project both modes as values", body)
	}
}

// TS-04-01 (WK-05): GET /local/sessions/cwds returns the discoverer's candidate list, in its order,
// PLUS the env's configured launch folder (asserted on the decoded struct, not raw bytes) —
// unauthenticated (no token).
func TestLocalSessionsCwds_Unauthenticated_ReturnsCandidates(t *testing.T) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{}, &internaltest.FakeSessions{})
	rt.Cwds = &internaltest.FakeCwds{Report: contracts.SessionCwdsResponse{
		Cwds:          []string{"Repo", "Repo/docs"},
		ConfiguredCwd: "Elsewhere",
	}}
	rec := do(t, server.NewLocal(rt), "GET", "/local/sessions/cwds", "") // no token
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp contracts.SessionCwdsResponse
	decode(t, rec, &resp)
	want := []string{"Repo", "Repo/docs"}
	if len(resp.Cwds) != 2 || resp.Cwds[0] != want[0] || resp.Cwds[1] != want[1] {
		t.Errorf("Cwds = %v, want %v", resp.Cwds, want)
	}
	if resp.ConfiguredCwd != "Elsewhere" {
		t.Errorf("ConfiguredCwd = %q, want Elsewhere", resp.ConfiguredCwd)
	}
}

// An empty discovery answers the configured launch folder alone: `cwds` drops on empty (the Go
// projection's omitempty), `configuredCwd` carries no omitempty and is always on the wire, so the
// body is never a bare {}.
func TestLocalSessionsCwds_EmptyList(t *testing.T) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{}, &internaltest.FakeSessions{})
	rt.Cwds = &internaltest.FakeCwds{Report: contracts.SessionCwdsResponse{Cwds: []string{}, ConfiguredCwd: "proj"}}
	rec := do(t, server.NewLocal(rt), "GET", "/local/sessions/cwds", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp contracts.SessionCwdsResponse
	decode(t, rec, &resp)
	if len(resp.Cwds) != 0 {
		t.Errorf("Cwds = %v, want empty", resp.Cwds)
	}
	if body := rec.Body.String(); !strings.Contains(body, `"configuredCwd":"proj"`) || strings.Contains(body, `"cwds"`) {
		t.Errorf("body = %s, want the configured folder present and the empty cwds key absent", body)
	}
}

// doBody issues a request with a JSON body string (the localhost POST carries a StartRequest).
func doBody(t *testing.T, h http.Handler, method, path, body string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

// TS-01-03: POST /local/sessions -> 200 + SessionOpResult, no token. An empty body forwards the
// default cwd "".
func TestLocalStart(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{
		Name: "claude", SessionId: "new-id", State: contracts.SessionStateRunning,
	}}
	rec := do(t, localHandler(fake), "POST", "/local/sessions", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var op contracts.SessionOpResult
	decode(t, rec, &op)
	if op.Name != "claude" || op.SessionId != "new-id" || op.State != contracts.SessionStateRunning {
		t.Errorf("op = %+v, want claude/new-id/running", op)
	}
	if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "" {
		t.Errorf("Start cwds = %v, want one empty-cwd default", fake.StartCwds)
	}
}

// TS-05-03 (WK-08/RE-06): a {cwd} body forwards that cwd verbatim to Start.
func TestLocalStartForwardsCwd(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning}}
	rec := doBody(t, localHandler(fake), "POST", "/local/sessions", `{"cwd":"/home/me"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "/home/me" {
		t.Errorf("Start cwds = %v, want [/home/me]", fake.StartCwds)
	}
}

// TS-05-04 (WK-09): a malformed body is forgiven — Start receives "" (default), no 4xx.
func TestLocalStartMalformedBodyDefaults(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning}}
	rec := doBody(t, localHandler(fake), "POST", "/local/sessions", `{not json`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 (forgiving decode, no 4xx)", rec.Code)
	}
	if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "" {
		t.Errorf("Start cwds = %v, want one empty-cwd default", fake.StartCwds)
	}
}

// TS-01-04: POST /local/sessions non-survival -> 500 internal problem+json.
func TestLocalStartNonSurvival500(t *testing.T) {
	fake := &internaltest.FakeSessions{StartErr: fmt.Errorf("did not survive")}
	rec := do(t, localHandler(fake), "POST", "/local/sessions", "")
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("status = %d, want 500", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
		t.Errorf("content-type = %q, want problem+json", ct)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "internal" {
		t.Errorf("problem type = %q, want internal", prob.Type)
	}
}

// TS-01-05: GET /local/sessions/{name} -> 200 + the UNIFIED StatusSnapshot for an interactive name
// (slice 075: the route reshaped from the old connect-info SessionView), no token. The Drive
// coordinator dispatches a non-headless name to the interactive Status.
func TestLocalStatus(t *testing.T) {
	now := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	attached := true
	fake := &internaltest.FakeSessions{StatusView: contracts.StatusSnapshot{
		Name: "claude", Mode: contracts.SessionModeInteractive, Cwd: "proj", LastActivityAt: now, Attached: &attached,
	}}
	rec := do(t, localHandler(fake), "GET", "/local/sessions/claude", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var snap contracts.StatusSnapshot
	decode(t, rec, &snap)
	if snap.Name != "claude" || snap.Mode != contracts.SessionModeInteractive || snap.Attached == nil || !*snap.Attached {
		t.Errorf("snap = %+v, want claude/interactive/attached", snap)
	}
}

// TS-01-06: GET /local/sessions/{name} unknown -> 404 not-found problem+json.
func TestLocalStatusUnknown404(t *testing.T) {
	fake := &internaltest.FakeSessions{StatusErr: session.ErrUnknownSession}
	rec := do(t, localHandler(fake), "GET", "/local/sessions/nope", "")
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
		t.Errorf("content-type = %q, want problem+json", ct)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "not-found" {
		t.Errorf("problem type = %q, want not-found", prob.Type)
	}
}

// TS-01-07: every /local/* route answers normally with NO Authorization header (no 401).
func TestLocalRoutesUnauthenticated(t *testing.T) {
	fake := &internaltest.FakeSessions{
		ListLocalReport: contracts.SessionListResponse{Sessions: []contracts.SessionView{}},
		OpResult:        contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning},
		StatusView:      contracts.StatusSnapshot{Name: "claude", Mode: contracts.SessionModeInteractive},
	}
	h := localHandler(fake)
	for _, tc := range []struct{ method, path string }{
		{"GET", "/local/sessions"},
		{"POST", "/local/sessions"},
		{"GET", "/local/sessions/claude"},
		{"POST", "/local/viewers"},
	} {
		rec := do(t, h, tc.method, tc.path, "") // no token
		if rec.Code == http.StatusUnauthorized {
			t.Errorf("%s %s = 401, want unauthenticated localhost surface", tc.method, tc.path)
		}
	}
}

// --- TS-06: the started-session report endpoint (POST /local/sessions/started). ---

// TS-06-01: a valid report body reaches Sessions.ReportStarted with the decoded fields, and the
// handler answers 204 (no token).
func TestLocalReportStartedDecodesAndForwards(t *testing.T) {
	fake := &internaltest.FakeSessions{}
	body := `{"name":"claude","sessionId":"sess-9","cwd":"/work/proj/sub","lastActivityAt":"2026-06-19T12:00:00Z","source":"startup"}`
	rec := doBody(t, localHandler(fake), "POST", "/local/sessions/started", body)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	if len(fake.ReportStartedCalls) != 1 {
		t.Fatalf("ReportStarted calls = %d, want 1", len(fake.ReportStartedCalls))
	}
	got := fake.ReportStartedCalls[0]
	if got.Name != "claude" || got.SessionId != "sess-9" || got.Cwd != "/work/proj/sub" ||
		got.LastActivityAt != "2026-06-19T12:00:00Z" || got.Source != "startup" {
		t.Errorf("ReportStarted got = %+v, want all fields decoded from the body", got)
	}
}

// TS-06-02: a malformed/empty body is decoded forgivingly — the handler still answers 204 and
// forwards a zero-valued report (no 4xx; the localhost surface is the trusted in-pod client).
func TestLocalReportStartedForgivesMalformedBody(t *testing.T) {
	for _, body := range []string{``, `{not json`} {
		fake := &internaltest.FakeSessions{}
		rec := doBody(t, localHandler(fake), "POST", "/local/sessions/started", body)
		if rec.Code != http.StatusNoContent {
			t.Fatalf("body %q: status = %d, want 204 (forgiving decode, no 4xx)", body, rec.Code)
		}
		if len(fake.ReportStartedCalls) != 1 || fake.ReportStartedCalls[0].Name != "" {
			t.Errorf("body %q: ReportStarted = %+v, want one zero-valued call", body, fake.ReportStartedCalls)
		}
	}
}

// TS-06-03: the report route is mounted ONLY on the localhost mux — a request for it against the
// surface-③ pod-IP mux (server.New) is 404 (the bind is the boundary; the route is never added).
func TestLocalReportRouteNotMountedOnSurface3(t *testing.T) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true}, &internaltest.FakeSessions{})
	rt = readyWith(rt)
	rec := doBody(t, server.New(rt), "POST", "/local/sessions/started", `{"name":"claude"}`)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("/local/sessions/started on surface-③ mux = %d, want 404 (not mounted)", rec.Code)
	}
}

// --- CT-P3: the turn-boundary poke (POST /local/sessions/activity). ---

// CT-P3-06: the Claude turn-boundary hook's bodyless POST folds the moved display fields onto the
// registry and answers 204 — and the controller is signalled EXACTLY ONCE either way. A fold that
// wrote has already poked through the sole registry writer (D126), so the route stays quiet; a fold
// that wrote nothing leaves the route's own poke as the fallback, which is the interactive kind's
// turn boundary reaching the controller without anyone polling for it.
func TestLocalActivityFoldsThenSignalsOnce(t *testing.T) {
	for _, tc := range []struct {
		name      string
		foldWrote bool
		wantFired int
	}{
		{"the fold wrote (its persist poked)", true, 0},
		{"the fold wrote nothing (the route pokes)", false, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sessions := &internaltest.FakeSessions{FoldWrote: tc.foldWrote}
			rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{}, sessions)
			fired := 0
			rt.StatusSignal = func() { fired++ }
			rec := doBody(t, server.NewLocal(rt), "POST", session.ActivityRoutePath, "")
			if rec.Code != http.StatusNoContent {
				t.Fatalf("status = %d, want 204", rec.Code)
			}
			if sessions.FoldCalls != 1 {
				t.Errorf("folds = %d, want 1 — the route's body is the fold", sessions.FoldCalls)
			}
			if fired != tc.wantFired {
				t.Errorf("status signals fired by the route = %d, want %d", fired, tc.wantFired)
			}
		})
	}
}

// CT-P3-07: a runtime whose StatusSignal was never wired still answers — the no-op default means the
// route never calls nil on the no-change fallback.
func TestLocalActivityDefaultSignalIsNoOp(t *testing.T) {
	rec := doBody(t, localHandler(&internaltest.FakeSessions{}), "POST", session.ActivityRoutePath, "")
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
}

// CT-P3-08: the activity route is mounted ONLY on the localhost mux — against the surface-③ pod-IP
// mux it is 404, like the started-session report.
func TestLocalActivityRouteNotMountedOnSurface3(t *testing.T) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true}, &internaltest.FakeSessions{})
	rt = readyWith(rt)
	rec := doBody(t, server.New(rt), "POST", session.ActivityRoutePath, "")
	if rec.Code != http.StatusNotFound {
		t.Fatalf("%s on surface-③ mux = %d, want 404 (not mounted)", session.ActivityRoutePath, rec.Code)
	}
}

// --- TS-02: the bind boundary (BND-02) — the routing/handler split the bind enforces. ---

// TS-02-01: /local/sessions against the 0.0.0.0 surface-③ mux (server.New) is 404 — the
// /local/* routes are NOT mounted there.
func TestLocalRouteNotMountedOnSurface3(t *testing.T) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true}, &internaltest.FakeSessions{})
	rt = readyWith(rt)
	rec := do(t, server.New(rt), "GET", "/local/sessions", authToken)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("/local/sessions on surface-③ mux = %d, want 404 (not mounted)", rec.Code)
	}
}

// TS-02-02: surface-③ /status against server.New with NO token is 401 — surface ③ still needs
// a token (proving the boundary is the bind, not a path check).
func TestSurface3StillRequiresToken(t *testing.T) {
	rt := internaltest.MakeRuntimeWith(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true}, &internaltest.FakeSessions{})
	rt = readyWith(rt)
	rec := do(t, server.New(rt), "GET", "/status", "") // no token
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("/status on surface-③ mux without a token = %d, want 401", rec.Code)
	}
}

// TS-02-03: /local/sessions against the localhost mux (server.NewLocal) is 200 with NO token —
// the localhost routes are mounted here and need no token.
func TestLocalRouteServedNoToken(t *testing.T) {
	fake := &internaltest.FakeSessions{ListLocalReport: contracts.SessionListResponse{Sessions: []contracts.SessionView{}}}
	rec := do(t, server.NewLocal(internaltest.MakeRuntimeWith(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true}, fake)), "GET", "/local/sessions", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("/local/sessions on localhost mux without a token = %d, want 200", rec.Code)
	}
}

// The worker-local create seeds nothing: initialPrompt is surface ③'s field alone, so the localhost
// body has none and a key by that name is ignored like any other extra field.
func TestLocalStartSeedsNoInitialPrompt(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning}}
	rec := doBody(t, localHandler(fake), "POST", "/local/sessions", `{"cwd":"/home/me","initialPrompt":"seed me"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.StartPrompts) != 1 || fake.StartPrompts[0] != "" {
		t.Errorf("Start prompts = %v, want one empty (the localhost create carries no instruction)", fake.StartPrompts)
	}
}

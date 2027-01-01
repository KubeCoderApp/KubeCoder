package server_test

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/setupstate"
)

const authToken = "env-token"

// readyRuntime builds a runtime with an immediately-ready setup state (no steps), mirroring
// the Python _client helper.
func readyRuntime(opts internaltest.SettingsOpts) *runtime.Runtime {
	rt := internaltest.MakeRuntime(opts)
	state := setupstate.New(nil)
	setupstate.RunSetup(nil, state)
	rt.SetupState = state
	return rt
}

func defaultOpts() internaltest.SettingsOpts {
	return internaltest.SettingsOpts{ControlToken: authToken, HasToken: true, Tunnel: true}
}

// readyRuntimeWith builds a ready runtime with the given Sessions fake.
func readyRuntimeWith(opts internaltest.SettingsOpts, sessions runtime.Sessions) *runtime.Runtime {
	rt := internaltest.MakeRuntimeWith(opts, sessions)
	return readyWith(rt)
}

// readyWith makes an already-built runtime ready (no setup steps -> immediately ready).
func readyWith(rt *runtime.Runtime) *runtime.Runtime {
	state := setupstate.New(nil)
	setupstate.RunSetup(nil, state)
	rt.SetupState = state
	return rt
}

func do(t *testing.T, h http.Handler, method, path, token string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(method, path, nil)
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func decode(t *testing.T, rec *httptest.ResponseRecorder, v any) {
	t.Helper()
	if err := json.Unmarshal(rec.Body.Bytes(), v); err != nil {
		t.Fatalf("decode body %q: %v", rec.Body.String(), err)
	}
}

// doBodyToken sends a request with a JSON body string AND a bearer token (the surface-③ POST
// /sessions cwd-passthrough tests — the unauthenticated doBody helper carries no token).
func doBodyToken(t *testing.T, h http.Handler, method, path, token, body string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestHealthz(t *testing.T) {
	h := server.New(readyRuntime(defaultOpts()))
	rec := do(t, h, "GET", "/healthz", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var body map[string]string
	decode(t, rec, &body)
	if body["status"] != "ok" {
		t.Errorf("body = %v, want {status:ok}", body)
	}
}

func TestReadyz503UntilDone(t *testing.T) {
	rt := internaltest.MakeRuntime(defaultOpts())
	rt.SetupState = setupstate.New([]string{"github-auth", "launch-claude"})
	h := server.New(rt)

	rec := do(t, h, "GET", "/readyz", "")
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", rec.Code)
	}
	var report contracts.ReadyzReport
	decode(t, rec, &report)
	if report.Ready {
		t.Errorf("ready = true, want false")
	}
	if len(report.Steps) != 2 || report.Steps[0].Status != "pending" || report.Steps[1].Status != "pending" {
		t.Errorf("steps = %+v, want both pending", report.Steps)
	}
}

func TestReadyz200WhenDone(t *testing.T) {
	rt := internaltest.MakeRuntime(defaultOpts())
	state := setupstate.New([]string{"github-auth", "launch-claude"})
	setupstate.RunSetup([]setupstate.Step{
		{Name: "github-auth", Run: func() error { return nil }, Enabled: true},
		{Name: "launch-claude", Run: func() error { return nil }, Enabled: true},
	}, state)
	rt.SetupState = state
	h := server.New(rt)

	rec := do(t, h, "GET", "/readyz", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var report contracts.ReadyzReport
	decode(t, rec, &report)
	if !report.Ready || report.Phase != "ready" {
		t.Errorf("ready=%v phase=%q, want ready=true phase=ready", report.Ready, report.Phase)
	}
	if report.Steps[0].Status != "done" || report.Steps[1].Status != "done" {
		t.Errorf("steps = %+v, want both done", report.Steps)
	}
}

func TestStatusRequiresToken(t *testing.T) {
	h := server.New(readyRuntime(defaultOpts()))

	noTok := do(t, h, "GET", "/status", "")
	if noTok.Code != http.StatusUnauthorized {
		t.Fatalf("no-token status = %d, want 401", noTok.Code)
	}
	if ct := noTok.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
		t.Errorf("content-type = %q, want problem+json", ct)
	}
	var prob contracts.Problem
	decode(t, noTok, &prob)
	if prob.Type != "unauthenticated" {
		t.Errorf("problem type = %q, want unauthenticated", prob.Type)
	}

	wrong := do(t, h, "GET", "/status", "not-it")
	if wrong.Code != http.StatusUnauthorized {
		t.Errorf("wrong-token status = %d, want 401", wrong.Code)
	}

	ok := do(t, h, "GET", "/status", authToken)
	if ok.Code != http.StatusOK {
		t.Fatalf("valid-token status = %d, want 200", ok.Code)
	}
	var ws contracts.WorkerStatus
	decode(t, ok, &ws)
	if ws.EnvId != "ns-proj-abc123" {
		t.Errorf("envId = %q, want ns-proj-abc123", ws.EnvId)
	}
}

// The claudeCode block left /status with the default-session seed (slice 200): the payload carries
// no such key, while the two capabilities that stayed still report.
func TestStatusServesNoClaudeCodeBlockAndStillReportsTheCapabilities(t *testing.T) {
	rec := do(t, server.New(readyRuntime(defaultOpts())), "GET", "/status", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if strings.Contains(rec.Body.String(), "claudeCode") {
		t.Errorf("raw body should carry no claudeCode key: %s", rec.Body.String())
	}
	var ws contracts.WorkerStatus
	decode(t, rec, &ws)
	if ws.CodeTunnel.State != contracts.TunnelStateInactive {
		t.Errorf("codeTunnel.state = %q, want inactive", ws.CodeTunnel.State)
	}
	if ws.Sshd.State == "" {
		t.Errorf("sshd.state is empty, want the fake's reported state")
	}
}

// /status carries the environment's use exactly as the use seam reports it, camelCase on the wire,
// and an environment with nothing recorded sends no lastUsedAt key at all.
func TestStatusCarriesTheEnvironmentsUse(t *testing.T) {
	at := time.Date(2026, 10, 9, 8, 30, 0, 0, time.UTC)
	rt := readyRuntime(defaultOpts())
	rt.EnvUse = &internaltest.FakeEnvUse{Report: contracts.EnvActivity{InUse: true, LastUsedAt: &at}}
	rec := do(t, server.New(rt), "GET", "/status", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), `"activity":{"inUse":true,"lastUsedAt":"2026-10-09T08:30:00Z"}`) {
		t.Errorf("body carries no activity as reported: %s", rec.Body.String())
	}

	rt.EnvUse = &internaltest.FakeEnvUse{}
	rec = do(t, server.New(rt), "GET", "/status", authToken)
	if !strings.Contains(rec.Body.String(), `"activity":{"inUse":false}`) {
		t.Errorf("body for an environment with nothing recorded: %s", rec.Body.String())
	}
}

func TestStatusCarriesSetupBlock(t *testing.T) { // TS-04-01
	rt := readyRuntime(defaultOpts())
	want := &contracts.SetupStatus{
		Overall: contracts.SetupStepStatusFailed,
		Steps: []contracts.SetupStep{
			{Name: "apt-update", Command: "apt-get update", Status: contracts.SetupStepStatusSucceeded},
			{Name: "apt-install", Command: "apt-get install -y", Status: contracts.SetupStepStatusSkipped},
			{Name: "setup-1", Command: "make build", Status: contracts.SetupStepStatusFailed, OutputTail: "boom"},
		},
	}
	internaltest.SeedSetupStatus(rt, want)
	h := server.New(rt)

	rec := do(t, h, "GET", "/status", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var ws contracts.WorkerStatus
	decode(t, rec, &ws)
	if ws.Setup == nil {
		t.Fatal("WorkerStatus.Setup = nil, want the seeded setup block")
	}
	if ws.Setup.Overall != contracts.SetupStepStatusFailed {
		t.Errorf("setup.overall = %q, want failed", ws.Setup.Overall)
	}
	if len(ws.Setup.Steps) != len(want.Steps) {
		t.Fatalf("setup.steps = %d, want %d", len(ws.Setup.Steps), len(want.Steps))
	}
	for i := range want.Steps {
		if ws.Setup.Steps[i] != want.Steps[i] {
			t.Errorf("step %d = %+v, want %+v", i, ws.Setup.Steps[i], want.Steps[i])
		}
	}
}

// CT-P6-01 (successor to TS-155-06 + the surviving halves of TS-160-06/07): `setupFinal` claims the
// sequence's LAST status and nothing earlier — false for every unfinished `overall`, including
// `succeeded`, which reads that way in every gap between one step's outcome and the next being
// appended. The terminal publish flips it, and the response still carries the advisory `setup` block
// alongside it (both halves read under one lock).
func TestStatusReportsSetupFinalOnlyForTheTerminalPublish(t *testing.T) {
	for _, overall := range []contracts.SetupStepStatus{
		contracts.SetupStepStatusRunning,
		contracts.SetupStepStatusSucceeded,
		contracts.SetupStepStatusFailed,
	} {
		rt := readyRuntime(defaultOpts())
		internaltest.SeedSetupStatus(rt, &contracts.SetupStatus{Overall: overall})
		rec := do(t, server.New(rt), "GET", "/status", authToken)
		if rec.Code != http.StatusOK {
			t.Fatalf("GET /status = %d, want 200", rec.Code)
		}
		var ws contracts.WorkerStatus
		decode(t, rec, &ws)
		if ws.SetupFinal {
			t.Errorf("setupFinal for an unfinished %q status = true, want false", overall)
		}
	}

	rt := readyRuntime(defaultOpts())
	internaltest.SeedFinalSetupStatus(rt, &contracts.SetupStatus{
		Overall: contracts.SetupStepStatusFailed,
		Steps: []contracts.SetupStep{
			{Name: "apt-update", Command: "apt-get update", Status: contracts.SetupStepStatusSucceeded},
			{Name: "setup-1", Command: "make build", Status: contracts.SetupStepStatusFailed, OutputTail: "boom"},
		},
	})
	rec := do(t, server.New(rt), "GET", "/status", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /status = %d, want 200", rec.Code)
	}
	var ws contracts.WorkerStatus
	decode(t, rec, &ws)
	if !ws.SetupFinal {
		t.Errorf("setupFinal for the sequence's last status = false, want true")
	}
	if ws.Setup == nil || ws.Setup.Overall != contracts.SetupStepStatusFailed || len(ws.Setup.Steps) != 2 {
		t.Fatalf("setup block alongside the final claim = %+v, want the failed two-step status", ws.Setup)
	}
}

func TestStatusOmitsSetupWhenEmpty(t *testing.T) { // TS-04-02
	rt := readyRuntime(defaultOpts()) // empty holder, nothing published
	h := server.New(rt)

	rec := do(t, h, "GET", "/status", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var ws contracts.WorkerStatus
	decode(t, rec, &ws)
	if ws.Setup != nil {
		t.Errorf("WorkerStatus.Setup = %+v, want nil (absent until produced)", ws.Setup)
	}
	// The setup key must be absent from the raw JSON, not present as null/{}.
	if strings.Contains(rec.Body.String(), "\"setup\"") {
		t.Errorf("raw body should omit the setup key: %s", rec.Body.String())
	}
}

// CT-P2-01: /status carries the WHOLE cross-kind session set, both kinds each with its `mode`, and
// it reads the SAME merge surface ③'s GET /sessions serves (Drive.List) — the deliberately-different
// ListLocalResp proves it is not the localhost list's recency order that reaches the controller.
func TestStatusCarriesTheCrossKindSessionSet(t *testing.T) {
	now := time.Date(2026, 8, 31, 12, 0, 0, 0, time.UTC)
	rt := readyRuntime(defaultOpts())
	rt.Drive = &internaltest.FakeDrive{
		ListResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
			{Name: "claude", State: contracts.SessionStateRunning, Mode: contracts.SessionModeInteractive, Cwd: "proj", LastActivityAt: now, Title: "fix the auth flow"},
			{Name: "claude-2", State: contracts.SessionStateRunning, Mode: contracts.SessionModeHeadless, Cwd: "proj", LastActivityAt: now.Add(-time.Hour), Title: "claude-2"},
		}},
		ListLocalResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
			{Name: "localhost-only", State: contracts.SessionStateRunning, Mode: contracts.SessionModeInteractive, Cwd: "proj"},
		}},
	}

	rec := do(t, server.New(rt), "GET", "/status", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var ws contracts.WorkerStatus
	decode(t, rec, &ws)
	if len(ws.Sessions) != 2 {
		t.Fatalf("sessions = %+v, want the two-entry cross-kind set", ws.Sessions)
	}
	if ws.Sessions[0].Name != "claude" || ws.Sessions[1].Name != "claude-2" {
		t.Errorf("names = %q/%q, want claude/claude-2 in ③'s name order", ws.Sessions[0].Name, ws.Sessions[1].Name)
	}
	if ws.Sessions[0].Mode != contracts.SessionModeInteractive || ws.Sessions[1].Mode != contracts.SessionModeHeadless {
		t.Errorf("modes = %q/%q, want interactive/headless", ws.Sessions[0].Mode, ws.Sessions[1].Mode)
	}
	if ws.Sessions[0].Title != "fix the auth flow" {
		t.Errorf("title = %q, want \"fix the auth flow\"", ws.Sessions[0].Title)
	}
}

// CT-P2-02: absence is the empty list — a session-less worker sends no `sessions` key at all, never
// null and never [].
func TestStatusOmitsSessionsWhenNone(t *testing.T) {
	rec := do(t, server.New(readyRuntime(defaultOpts())), "GET", "/status", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var ws contracts.WorkerStatus
	decode(t, rec, &ws)
	if len(ws.Sessions) != 0 {
		t.Errorf("sessions = %+v, want none", ws.Sessions)
	}
	if strings.Contains(rec.Body.String(), "\"sessions\"") {
		t.Errorf("raw body should omit the sessions key: %s", rec.Body.String())
	}
}

func TestReadyz200WhenSetupFailed(t *testing.T) { // TS-04-03, BND-01
	rt := readyRuntime(defaultOpts())
	internaltest.SeedSetupStatus(rt, &contracts.SetupStatus{
		Overall: contracts.SetupStepStatusFailed,
		Steps: []contracts.SetupStep{
			{Name: "setup-1", Command: "make build", Status: contracts.SetupStepStatusFailed, OutputTail: "boom"},
		},
	})
	h := server.New(rt)

	rec := do(t, h, "GET", "/readyz", "")
	if rec.Code != http.StatusOK {
		t.Fatalf("/readyz status = %d, want 200 (advisory setup never gates readiness)", rec.Code)
	}
	var report contracts.ReadyzReport
	decode(t, rec, &report)
	if !report.Ready {
		t.Errorf("ready = false, want true despite a failed setup")
	}
}

func TestStatusRejectsWhenNoTokenConfigured(t *testing.T) {
	// No configured control token -> any presented token is rejected (unset-expected).
	opts := internaltest.SettingsOpts{HasToken: false, Tunnel: true}
	h := server.New(readyRuntime(opts))
	rec := do(t, h, "GET", "/status", "anything")
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "unauthenticated" {
		t.Errorf("problem type = %q, want unauthenticated", prob.Type)
	}
}

func TestCodeTunnelStatusEnabled(t *testing.T) {
	h := server.New(readyRuntime(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true, Tunnel: true}))
	rec := do(t, h, "GET", "/capabilities/code-tunnel", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var ts contracts.TunnelStatus
	decode(t, rec, &ts)
	if ts.State != contracts.TunnelStateInactive {
		t.Errorf("state = %q, want inactive", ts.State)
	}
}

func TestCodeTunnelDisabled409(t *testing.T) {
	h := server.New(readyRuntime(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true, Tunnel: false}))

	for _, tc := range []struct {
		method, path string
	}{
		{"GET", "/capabilities/code-tunnel"},
		{"POST", "/capabilities/code-tunnel/start"},
		{"POST", "/capabilities/code-tunnel/stop"},
	} {
		rec := do(t, h, tc.method, tc.path, authToken)
		if rec.Code != http.StatusConflict {
			t.Errorf("%s %s status = %d, want 409", tc.method, tc.path, rec.Code)
			continue
		}
		if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
			t.Errorf("%s %s content-type = %q, want problem+json", tc.method, tc.path, ct)
		}
		var prob contracts.Problem
		decode(t, rec, &prob)
		if prob.Type != "capability-unavailable" {
			t.Errorf("%s %s problem type = %q, want capability-unavailable", tc.method, tc.path, prob.Type)
		}
	}
}

func TestCodeTunnelStopIdempotent(t *testing.T) {
	h := server.New(readyRuntime(internaltest.SettingsOpts{ControlToken: authToken, HasToken: true, Tunnel: true}))
	first := do(t, h, "POST", "/capabilities/code-tunnel/stop", authToken)
	if first.Code != http.StatusNoContent {
		t.Fatalf("first stop status = %d, want 204", first.Code)
	}
	second := do(t, h, "POST", "/capabilities/code-tunnel/stop", authToken)
	if second.Code != http.StatusNoContent {
		t.Errorf("second stop status = %d, want 204 (idempotent)", second.Code)
	}
}

// --- surface-③ /sessions routes (TS-05) ---

func TestListSessions(t *testing.T) { // TS-05-01
	fake := &internaltest.FakeSessions{ListReport: contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "claude", State: contracts.SessionStateRunning, Cwd: "proj", LastActivityAt: time.Now().UTC(), Title: "fix the auth flow"},
		{Name: "claude-2", State: contracts.SessionStateStopped, Cwd: "proj", LastActivityAt: time.Now().UTC(), Title: "claude-2"},
	}}}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := do(t, h, "GET", "/sessions", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var list contracts.SessionListResponse
	decode(t, rec, &list)
	if len(list.Sessions) != 2 {
		t.Fatalf("sessions = %d, want 2", len(list.Sessions))
	}
	if list.Sessions[0].State != contracts.SessionStateRunning || list.Sessions[1].State != contracts.SessionStateStopped {
		t.Errorf("states = %q/%q, want running/stopped", list.Sessions[0].State, list.Sessions[1].State)
	}
	// The title is PRESENT on surface ③ (slice 126 — it travels north; the old summary split is gone).
	if list.Sessions[0].Title != "fix the auth flow" {
		t.Errorf("surface-③ title = %q, want \"fix the auth flow\"", list.Sessions[0].Title)
	}
	// was-running must never appear as a live state.
	for _, s := range list.Sessions {
		if string(s.State) == "was-running" {
			t.Errorf("was-running surfaced on live view: %+v", s)
		}
	}
}

func TestListSessionsEmpty(t *testing.T) { // TS-05-02
	fake := &internaltest.FakeSessions{ListReport: contracts.SessionListResponse{Sessions: []contracts.SessionView{}}}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := do(t, h, "GET", "/sessions", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var list contracts.SessionListResponse
	decode(t, rec, &list)
	if len(list.Sessions) != 0 {
		t.Errorf("sessions = %d, want 0", len(list.Sessions))
	}
}

func TestStartSession(t *testing.T) { // TS-05-02 (WK-06): a no-body start defaults to cwd ""
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{
		Name: "claude", SessionId: "new-id", State: contracts.SessionStateRunning,
	}}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := do(t, h, "POST", "/sessions", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var op contracts.SessionOpResult
	decode(t, rec, &op)
	if op.Name != "claude" || op.SessionId != "new-id" || op.State != contracts.SessionStateRunning {
		t.Errorf("op = %+v, want claude/new-id/running", op)
	}
	// A no-body (today's cwd-less) start forwards the empty-cwd default and false suppressEmit.
	if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "" {
		t.Errorf("Start cwds = %v, want one empty-cwd default", fake.StartCwds)
	}
	if len(fake.StartSuppress) != 1 || fake.StartSuppress[0] {
		t.Errorf("Start suppress = %v, want one false (surface-③ never suppresses)", fake.StartSuppress)
	}
}

// TS-05-01 (WK-06): a {"cwd":value} body forwards that cwd verbatim to Start(value,false).
func TestPostSessions_WithCwd_ForwardsToStart(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning}}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := doBodyToken(t, h, "POST", "/sessions", authToken, `{"cwd":"/work/Repo/docs"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "/work/Repo/docs" {
		t.Errorf("Start cwds = %v, want [/work/Repo/docs]", fake.StartCwds)
	}
	if len(fake.StartSuppress) != 1 || fake.StartSuppress[0] {
		t.Errorf("Start suppress = %v, want one false", fake.StartSuppress)
	}
}

// TS-05-03 (WK-06): a malformed body AND an extra-field body BOTH 200 (no 4xx) and start with cwd
// "" (cwd absent / not parseable). DisallowUnknownFields is deliberately NOT used.
func TestPostSessions_MalformedOrExtraFields_StartsEmptyCwd_No4xx(t *testing.T) {
	for _, body := range []string{
		`not json at all`,               // malformed -> decode error ignored -> cwd ""
		`{"suppressEmit":true,"foo":1}`, // extra fields, no cwd key -> cwd ""
	} {
		fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning}}
		h := server.New(readyRuntimeWith(defaultOpts(), fake))
		rec := doBodyToken(t, h, "POST", "/sessions", authToken, body)
		if rec.Code != http.StatusOK {
			t.Fatalf("body %q status = %d, want 200 (no 4xx)", body, rec.Code)
		}
		if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "" {
			t.Errorf("body %q Start cwds = %v, want [\"\"]", body, fake.StartCwds)
		}
	}
}

// TS-05-04 (WK-06): an explicit {"cwd":null} body -> nil *Cwd -> Start("",false).
func TestPostSessions_ExplicitNullCwd_StartsEmpty(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning}}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := doBodyToken(t, h, "POST", "/sessions", authToken, `{"cwd":null}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "" {
		t.Errorf("Start cwds = %v, want [\"\"]", fake.StartCwds)
	}
}

func TestStartSessionNonSurvival500(t *testing.T) { // TS-05-04
	fake := &internaltest.FakeSessions{StartErr: fmt.Errorf("did not survive")}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := do(t, h, "POST", "/sessions", authToken)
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

func TestDeleteSession(t *testing.T) { // TS-05-05
	fake := &internaltest.FakeSessions{}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := do(t, h, "DELETE", "/sessions/claude", authToken)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", rec.Code)
	}
	if rec.Body.Len() != 0 {
		t.Errorf("body = %q, want empty", rec.Body.String())
	}
	if len(fake.StopCalls) != 1 || fake.StopCalls[0] != "claude" {
		t.Errorf("stop calls = %v, want [claude]", fake.StopCalls)
	}
}

func TestDeleteSessionIdempotent(t *testing.T) { // TS-05-06
	fake := &internaltest.FakeSessions{} // Stop is a no-op success for an unknown name
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := do(t, h, "DELETE", "/sessions/unknown", authToken)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("status = %d, want 204 (idempotent)", rec.Code)
	}
}

func TestSessionsRequireToken(t *testing.T) { // TS-05-10
	h := server.New(readyRuntimeWith(defaultOpts(), &internaltest.FakeSessions{}))
	for _, tc := range []struct{ method, path string }{
		{"GET", "/sessions"},
		{"POST", "/sessions"},
		{"DELETE", "/sessions/claude"},
	} {
		rec := do(t, h, tc.method, tc.path, "") // no token
		if rec.Code != http.StatusUnauthorized {
			t.Errorf("%s %s status = %d, want 401", tc.method, tc.path, rec.Code)
			continue
		}
		if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
			t.Errorf("%s %s content-type = %q, want problem+json", tc.method, tc.path, ct)
		}
		var prob contracts.Problem
		decode(t, rec, &prob)
		if prob.Type != "unauthenticated" {
			t.Errorf("%s %s problem type = %q, want unauthenticated", tc.method, tc.path, prob.Type)
		}
	}
}

// TS-04-02 (WK-05): GET /local/sessions/cwds against the surface-③ pod-IP mux is 404 even with a
// valid token — the localhost route is mounted ONLY on server.NewLocal (the bind is the boundary).
func TestLocalSessionsCwds_NotOnSurface3Mux_Is404(t *testing.T) {
	h := server.New(readyRuntimeWith(defaultOpts(), &internaltest.FakeSessions{}))
	rec := do(t, h, "GET", "/local/sessions/cwds", authToken)
	if rec.Code != http.StatusNotFound {
		t.Errorf("status = %d, want 404 (localhost route not on the surface-③ mux)", rec.Code)
	}
}

// The surface-③ create forwards the body's first instruction to the manager seam verbatim — the
// session comes up already carrying it (V08).
func TestPostSessions_WithInitialPrompt_ForwardsToStart(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning}}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := doBodyToken(t, h, "POST", "/sessions", authToken, `{"cwd":"/work/Repo","initialPrompt":"Run slice 211"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.StartPrompts) != 1 || fake.StartPrompts[0] != "Run slice 211" {
		t.Errorf("Start prompts = %v, want [Run slice 211]", fake.StartPrompts)
	}
	if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "/work/Repo" {
		t.Errorf("Start cwds = %v, want [/work/Repo] (an instruction changes no cwd semantics)", fake.StartCwds)
	}
}

// Every body that names no instruction — absent, explicitly null, or unparseable — starts with none,
// on the same forgiving terms cwd has (no 4xx).
func TestPostSessions_WithoutInitialPrompt_StartsUnseeded(t *testing.T) {
	for _, body := range []string{`{"cwd":"/work/Repo"}`, `{"initialPrompt":null}`, `not json at all`, ``} {
		fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude", State: contracts.SessionStateRunning}}
		h := server.New(readyRuntimeWith(defaultOpts(), fake))
		rec := doBodyToken(t, h, "POST", "/sessions", authToken, body)
		if rec.Code != http.StatusOK {
			t.Fatalf("body %q status = %d, want 200 (no 4xx)", body, rec.Code)
		}
		if len(fake.StartPrompts) != 1 || fake.StartPrompts[0] != "" {
			t.Errorf("body %q Start prompts = %v, want [\"\"]", body, fake.StartPrompts)
		}
	}
}

// /status carries the web editor's entry exactly as the editor reports it — always present, and
// `opens` and the gate's `port` on the wire while it runs and absent while it does not.
func TestStatusCarriesTheEditor(t *testing.T) {
	opens := "/work/proj/proj.code-workspace"
	port := 44558
	for _, tc := range []struct {
		name   string
		report contracts.EditorStatus
		want   string
	}{
		{"running", contracts.EditorStatus{State: contracts.EditorStateRunning, Opens: &opens, Port: &port},
			`"editor":{"opens":"/work/proj/proj.code-workspace","port":44558,"state":"running"}`},
		{"failed", contracts.EditorStatus{State: contracts.EditorStateFailed}, `"editor":{"state":"failed"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rt := readyRuntime(defaultOpts())
			rt.Editor = &internaltest.FakeEditor{Report: tc.report}
			rec := do(t, server.New(rt), "GET", "/status", authToken)
			if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200", rec.Code)
			}
			if !strings.Contains(rec.Body.String(), tc.want) {
				t.Errorf("body is missing %s: %s", tc.want, rec.Body.String())
			}
		})
	}
}

// The controller reads the environment's editor token on a route of its own, under the control token;
// the token rides the body alone.
func TestEditorTokenRouteGivesTheToken(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	rt.Editor = &internaltest.FakeEditor{EditorToken: "4f1c9a2e7b3d5f60"}
	rec := do(t, server.New(rt), "GET", "/capabilities/editor/token", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if got := rec.Header().Get("Content-Type"); got != "application/json" {
		t.Errorf("content type = %q, want application/json", got)
	}
	if got := strings.TrimSpace(rec.Body.String()); got != `{"token":"4f1c9a2e7b3d5f60"}` {
		t.Errorf("body = %s, want the token alone", got)
	}
}

func TestEditorTokenRouteNeedsTheControlToken(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	rt.Editor = &internaltest.FakeEditor{EditorToken: "4f1c9a2e7b3d5f60"}
	for _, bearer := range []string{"", "wrong"} {
		rec := do(t, server.New(rt), "GET", "/capabilities/editor/token", bearer)
		if rec.Code != http.StatusUnauthorized {
			t.Errorf("bearer %q: status = %d, want 401", bearer, rec.Code)
		}
		if strings.Contains(rec.Body.String(), "4f1c9a2e7b3d5f60") {
			t.Errorf("bearer %q: the refusal carries the token: %s", bearer, rec.Body.String())
		}
	}
}

// An editor whose supervisor holds no token — none read or made yet, or one that cannot be written —
// answers 409 capability-unavailable.
func TestEditorTokenRouteWithoutATokenIsCapabilityUnavailable(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	rt.Editor = &internaltest.FakeEditor{}
	rec := do(t, server.New(rt), "GET", "/capabilities/editor/token", authToken)
	if rec.Code != http.StatusConflict {
		t.Fatalf("status = %d, want 409", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), `"type":"capability-unavailable"`) {
		t.Errorf("body = %s, want capability-unavailable", rec.Body.String())
	}
}

// The route logs nothing of the token.
func TestEditorTokenRouteLogsNothingOfTheToken(t *testing.T) {
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(previous) })
	rt := readyRuntime(defaultOpts())
	rt.Editor = &internaltest.FakeEditor{EditorToken: "4f1c9a2e7b3d5f60"}
	do(t, server.New(rt), "GET", "/capabilities/editor/token", authToken)
	if strings.Contains(logs.String(), "4f1c9a2e7b3d5f60") {
		t.Errorf("the log carries the token:\n%s", logs.String())
	}
}

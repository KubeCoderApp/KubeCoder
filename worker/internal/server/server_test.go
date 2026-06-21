package server_test

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/server"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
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

func TestClaudeCodeStatus(t *testing.T) {
	h := server.New(readyRuntime(defaultOpts()))
	rec := do(t, h, "GET", "/capabilities/claude-code", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var cc contracts.ClaudeCodeStatus
	decode(t, rec, &cc)
	if !cc.Enabled {
		t.Errorf("enabled = false, want true")
	}
	if cc.SessionState != "stopped" {
		t.Errorf("sessionState = %q, want stopped", cc.SessionState)
	}
}

// --- surface-③ /sessions routes (TS-05) ---

func TestListSessions(t *testing.T) { // TS-05-01
	fake := &internaltest.FakeSessions{ListReport: contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "claude", State: contracts.SessionStateRunning, Cwd: "proj", LastActivityAt: time.Now().UTC()},
		{Name: "claude-2", State: contracts.SessionStateStopped, Cwd: "proj", LastActivityAt: time.Now().UTC()},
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
	if list.Sessions[0].Summary != nil {
		t.Errorf("summary must be absent on surface ③")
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

func TestStartSession(t *testing.T) { // TS-05-03 + TS-06-01 (RE-04: surface-③ start is cwd-less)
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
	// The surface-③ start forwards a cwd-less default ("") — it never carries a per-session cwd.
	if len(fake.StartCwds) != 1 || fake.StartCwds[0] != "" {
		t.Errorf("Start cwds = %v, want one empty-cwd default (RE-04)", fake.StartCwds)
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

func TestClearSession(t *testing.T) { // TS-05-07
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{
		Name: "claude", SessionId: "fresh-id", State: contracts.SessionStateRunning,
	}}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := do(t, h, "POST", "/sessions/claude/clear", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var op contracts.SessionOpResult
	decode(t, rec, &op)
	if op.Name != "claude" || op.SessionId != "fresh-id" || op.State != contracts.SessionStateRunning {
		t.Errorf("op = %+v, want claude/fresh-id/running", op)
	}
}

func TestClearSessionUnknown404(t *testing.T) { // TS-05-08
	fake := &internaltest.FakeSessions{ClearErr: session.ErrUnknownSession}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := do(t, h, "POST", "/sessions/nope/clear", authToken)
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

func TestClearSessionNonSurvival500(t *testing.T) { // TS-05-09
	fake := &internaltest.FakeSessions{ClearErr: fmt.Errorf("did not survive")}
	h := server.New(readyRuntimeWith(defaultOpts(), fake))
	rec := do(t, h, "POST", "/sessions/claude/clear", authToken)
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("status = %d, want 500", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "internal" {
		t.Errorf("problem type = %q, want internal", prob.Type)
	}
}

func TestSessionsRequireToken(t *testing.T) { // TS-05-10
	h := server.New(readyRuntimeWith(defaultOpts(), &internaltest.FakeSessions{}))
	for _, tc := range []struct{ method, path string }{
		{"GET", "/sessions"},
		{"POST", "/sessions"},
		{"DELETE", "/sessions/claude"},
		{"POST", "/sessions/claude/clear"},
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

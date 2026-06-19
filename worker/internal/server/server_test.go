package server_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/server"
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

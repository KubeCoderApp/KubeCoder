package localclient_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
)

// TS-08-01: client.List decodes a SessionListResponse from the localhost route.
func TestClientList(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/local/sessions" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"sessions":[{"name":"claude","state":"running","cwd":"proj","lastActivityAt":"2026-06-19T12:00:00Z","summary":"hi"}]}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	resp, err := c.List()
	if err != nil {
		t.Fatalf("List: %v", err)
	}
	if len(resp.Sessions) != 1 || resp.Sessions[0].Name != "claude" {
		t.Fatalf("resp = %+v, want one claude session", resp)
	}
	if resp.Sessions[0].Summary == nil || *resp.Sessions[0].Summary != "hi" {
		t.Fatalf("summary = %v, want \"hi\"", resp.Sessions[0].Summary)
	}
}

// TS-05-01: client.Start posts {"cwd":"..."} and decodes a SessionOpResult.
func TestClientStart(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.Path != "/local/sessions" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		var req localclient.StartRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Errorf("decode request body: %v", err)
		}
		if req.Cwd != "/work/DesignAssistant" {
			t.Errorf("posted cwd = %q, want /work/DesignAssistant", req.Cwd)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"name":"claude-2","sessionId":"id-2","state":"running"}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	op, err := c.Start("/work/DesignAssistant")
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if op.Name != "claude-2" || op.SessionId != "id-2" || op.State != contracts.SessionStateRunning {
		t.Fatalf("op = %+v, want claude-2/id-2/running", op)
	}
}

// TS-05-02: an empty cwd posts {"cwd":""} (the default path) and still decodes the result.
func TestClientStartEmptyCwd(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req localclient.StartRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Errorf("decode request body: %v", err)
		}
		if req.Cwd != "" {
			t.Errorf("posted cwd = %q, want empty", req.Cwd)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"name":"claude","state":"running"}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	if _, err := c.Start(""); err != nil {
		t.Fatalf("Start: %v", err)
	}
}

// TS-08-03: a 500 problem+json response surfaces as a non-nil error.
func TestClientStartError(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"type":"internal","status":500,"title":"boom"}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	if _, err := c.Start("/work/x"); err == nil {
		t.Fatal("Start against 500 returned nil error, want non-nil")
	}
}

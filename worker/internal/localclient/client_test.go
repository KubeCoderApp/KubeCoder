package localclient_test

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
)

// TS-08-01: client.List decodes a SessionListResponse from the localhost route.
func TestClientList(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/local/sessions" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"sessions":[{"name":"claude","state":"running","cwd":"proj","lastActivityAt":"2026-06-19T12:00:00Z","title":"fix the auth flow"}]}`))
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
	if resp.Sessions[0].Title != "fix the auth flow" {
		t.Fatalf("title = %q, want \"fix the auth flow\"", resp.Sessions[0].Title)
	}
}

// TS-01-01: client.Cwds GETs /local/sessions/cwds and decodes the ordered candidate list together
// with the configured launch folder — the picker needs both.
func TestClientCwds(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/local/sessions/cwds" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"cwds":["KubeCoder/worker","KubeCoder"],"configuredCwd":"KubeCoder"}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	resp, err := c.Cwds()
	if err != nil {
		t.Fatalf("Cwds: %v", err)
	}
	if len(resp.Cwds) != 2 || resp.Cwds[0] != "KubeCoder/worker" || resp.Cwds[1] != "KubeCoder" {
		t.Fatalf("cwds = %v, want [KubeCoder/worker KubeCoder] in order", resp.Cwds)
	}
	if resp.ConfiguredCwd != "KubeCoder" {
		t.Fatalf("configuredCwd = %q, want KubeCoder", resp.ConfiguredCwd)
	}
}

// TS-01-02: a non-200 surfaces as the shared curated refusal and no candidate list.
func TestClientCwdsError(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"type":"internal","status":500,"title":"boom"}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	resp, err := c.Cwds()
	if !errors.Is(err, localclient.ErrRequestFailed) {
		t.Errorf("err = %v, want ErrRequestFailed", err)
	}
	if resp.Cwds != nil || resp.ConfiguredCwd != "" {
		t.Errorf("resp = %+v, want the zero response on error", resp)
	}
}

// V07: a status no op maps itself returns ONE curated refusal from all ten producers — no method, no
// path, no status code — so every `kc session` print site reads as one actionable sentence behind its
// own lead, and none needs a case of its own.
func TestUnmappedStatusIsOneCuratedRefusal(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"type":"internal","status":500,"title":"boom"}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	ops := []struct {
		name string
		call func() error
	}{
		{"List", func() error { _, err := c.List(); return err }},
		{"Cwds", func() error { _, err := c.Cwds(); return err }},
		{"Start", func() error { _, _, err := c.Start("/work/x", "", "", false); return err }},
		{"OpenExisting", func() error { _, err := c.OpenExisting("claude", "", ""); return err }},
		{"CreateHeadless", func() error { _, err := c.CreateHeadless(contracts.HeadlessCreateRequest{}); return err }},
		{"SendHeadless", func() error { return c.SendHeadless("claude", "hi") }},
		{"InterruptHeadless", func() error { return c.InterruptHeadless("claude") }},
		{"StatusSession", func() error { _, err := c.StatusSession("claude"); return err }},
		{"EndSession", func() error { return c.EndSession("claude") }},
		{"StreamResponse", func() error { _, err := c.StreamResponse(context.Background(), "claude", nil, 0); return err }},
	}
	for _, op := range ops {
		if err := op.call(); !errors.Is(err, localclient.ErrRequestFailed) {
			t.Errorf("%s against 500: err = %v, want ErrRequestFailed", op.name, err)
		}
	}

	msg := localclient.ErrRequestFailed.Error()
	for _, mechanism := range []string{"GET", "POST", "DELETE", "/local/", "status", "500"} {
		if strings.Contains(msg, mechanism) {
			t.Errorf("ErrRequestFailed = %q, must not name %q", msg, mechanism)
		}
	}
	if !strings.Contains(msg, "kc env restart") {
		t.Errorf("ErrRequestFailed = %q, want it to name what to do next", msg)
	}
}

// TS-01-03: an empty/absent cwds key decodes to a nil slice and no error (the empty-candidate case
// the funnel falls back on).
func TestClientCwdsEmpty(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	resp, err := c.Cwds()
	if err != nil {
		t.Fatalf("Cwds: %v", err)
	}
	if len(resp.Cwds) != 0 {
		t.Errorf("cwds = %v, want empty/nil (the omitted-key case)", resp.Cwds)
	}
}

// TS-05-01 / TS-13-01: client.Start posts {"cwd":"..."} and decodes a SessionOpResult + deliverable.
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
		if req.SuppressEmit {
			t.Errorf("suppressEmit = true, want false on the default create path")
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"name":"claude-2","sessionId":"id-2","state":"running","deliverable":true}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	op, deliverable, err := c.Start("/work/DesignAssistant", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if op.Name != "claude-2" || op.SessionId != "id-2" || op.State != contracts.SessionStateRunning {
		t.Fatalf("op = %+v, want claude-2/id-2/running", op)
	}
	if !deliverable {
		t.Errorf("deliverable = false, want true (the server reported it)")
	}
}

// TS-13-01 (suppress): client.Start(suppressEmit=true) posts {"suppressEmit":true}.
func TestClientStartSuppressEmit(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req localclient.StartRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Errorf("decode request body: %v", err)
		}
		if !req.SuppressEmit {
			t.Errorf("suppressEmit = false, want true (--attach create suppresses the emit)")
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"name":"claude","state":"running","deliverable":false}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	if _, _, err := c.Start("/work/x", "", "", true); err != nil {
		t.Fatalf("Start: %v", err)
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
		_, _ = w.Write([]byte(`{"name":"claude","state":"running","deliverable":false}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	if _, _, err := c.Start("", "", "", false); err != nil {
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
	if _, _, err := c.Start("/work/x", "", "", false); err == nil {
		t.Fatal("Start against 500 returned nil error, want non-nil")
	}
}

// TS-13-02: client.OpenExisting POSTs /local/sessions/{name}/open and decodes the deliverable flag.
func TestClientOpenExistingDecodesDeliverable(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.Path != "/local/sessions/claude-2/open" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"deliverable":true}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	deliverable, err := c.OpenExisting("claude-2", "", "")
	if err != nil {
		t.Fatalf("OpenExisting: %v", err)
	}
	if !deliverable {
		t.Errorf("deliverable = false, want true")
	}
}

// TS-13-03: a 404 on .../open surfaces as the typed ErrNotFound (so the CLI can branch on it).
func TestClientOpenExistingNotFound(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"type":"not-found","status":404,"title":"no session with that name"}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	_, err := c.OpenExisting("nope", "", "")
	if !errors.Is(err, localclient.ErrNotFound) {
		t.Fatalf("OpenExisting(unknown) err = %v, want localclient.ErrNotFound", err)
	}
}

// NewShortDeadline's client abandons a hung daemon at ITS bound rather than the 10s default: the
// handler here never answers, so only the short total timeout can end the call. (The shell-completion
// reads are the caller — a TAB press must not wait out a sick daemon.)
func TestNewShortDeadlineBoundsTheCall(t *testing.T) {
	hang := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, _ *http.Request) {
		<-hang
	}))
	defer func() { close(hang); srv.Close() }()

	start := time.Now()
	if _, err := localclient.NewShortDeadline(srv.URL, 50*time.Millisecond).List(); err == nil {
		t.Fatal("List against a hung daemon returned nil error, want the timeout")
	}
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Errorf("List returned after %v; the short deadline was not applied (the 10s default was)", elapsed)
	}
}

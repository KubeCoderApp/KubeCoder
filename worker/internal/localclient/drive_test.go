package localclient_test

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
)

// TestCreateHeadless posts the create request and decodes the create-time StatusSnapshot.
func TestCreateHeadless(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/local/sessions/headless" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"name":"claude-3","mode":"headless","cwd":"proj","lastActivityAt":"2026-07-11T12:00:00Z","status":"idle"}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	agent := "reviewer"
	snap, err := c.CreateHeadless(contracts.HeadlessCreateRequest{Agent: &agent})
	if err != nil {
		t.Fatalf("CreateHeadless: %v", err)
	}
	if snap.Name != "claude-3" || snap.Mode != contracts.SessionModeHeadless {
		t.Fatalf("snap = %+v, want claude-3/headless", snap)
	}
}

// TestSendHeadlessStatusMap maps 202→nil, 409→ErrBusy, 404→ErrNotFound, 500→ErrRequestFailed.
func TestSendHeadlessStatusMap(t *testing.T) {
	cases := []struct {
		status  int
		wantErr error // nil means "a non-sentinel error"; a sentinel means errors.Is match
		wantOK  bool  // true means no error
	}{
		{http.StatusAccepted, nil, true},
		{http.StatusConflict, localclient.ErrBusy, false},
		{http.StatusNotFound, localclient.ErrNotFound, false},
		{http.StatusInternalServerError, nil, false},
	}
	for _, tc := range cases {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodPost || r.URL.Path != "/local/sessions/headless/claude/messages" {
				t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
			}
			w.WriteHeader(tc.status)
		}))

		err := localclient.NewWithBaseURL(srv.URL).SendHeadless("claude", "hi")
		srv.Close()

		switch {
		case tc.wantOK:
			if err != nil {
				t.Errorf("status %d: SendHeadless err = %v, want nil", tc.status, err)
			}
		case tc.wantErr != nil:
			if !errors.Is(err, tc.wantErr) {
				t.Errorf("status %d: SendHeadless err = %v, want %v", tc.status, err, tc.wantErr)
			}
			// V08: the curated fall-through never swallows a case the client already tells apart.
			if errors.Is(err, localclient.ErrRequestFailed) {
				t.Errorf("status %d: SendHeadless err = %v, want the sentinel, not the fall-through", tc.status, err)
			}
		default:
			if !errors.Is(err, localclient.ErrRequestFailed) {
				t.Errorf("status %d: SendHeadless err = %v, want ErrRequestFailed", tc.status, err)
			}
		}
	}
}

// TestInterruptHeadless maps 204→nil and 404→ErrNotFound.
func TestInterruptHeadless(t *testing.T) {
	for _, tc := range []struct {
		status  int
		wantErr error
	}{
		{http.StatusNoContent, nil},
		{http.StatusNotFound, localclient.ErrNotFound},
	} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/local/sessions/headless/claude/interrupt" {
				t.Errorf("unexpected path %s", r.URL.Path)
			}
			w.WriteHeader(tc.status)
		}))
		err := localclient.NewWithBaseURL(srv.URL).InterruptHeadless("claude")
		srv.Close()
		if tc.wantErr == nil && err != nil {
			t.Errorf("status %d: err = %v, want nil", tc.status, err)
		}
		if tc.wantErr != nil && !errors.Is(err, tc.wantErr) {
			t.Errorf("status %d: err = %v, want %v", tc.status, err, tc.wantErr)
		}
	}
}

// TestStatusSession decodes a 200 snapshot and maps a 404 to ErrNotFound.
func TestStatusSession(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/local/sessions/claude" {
			t.Errorf("unexpected path %s", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"name":"claude","mode":"interactive","cwd":"proj","lastActivityAt":"2026-07-11T12:00:00Z","attached":true}`))
	}))
	c := localclient.NewWithBaseURL(srv.URL)
	snap, err := c.StatusSession("claude")
	srv.Close()
	if err != nil {
		t.Fatalf("StatusSession: %v", err)
	}
	if snap.Mode != contracts.SessionModeInteractive || snap.Attached == nil || !*snap.Attached {
		t.Fatalf("snap = %+v, want interactive/attached", snap)
	}

	srv404 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNotFound)
	}))
	defer srv404.Close()
	if _, err := localclient.NewWithBaseURL(srv404.URL).StatusSession("nope"); !errors.Is(err, localclient.ErrNotFound) {
		t.Fatalf("StatusSession(unknown) err = %v, want ErrNotFound", err)
	}
}

// TestEndSession issues a DELETE and treats a 204 as success (idempotent), a non-204 as an error.
func TestEndSession(t *testing.T) {
	var method, path string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		method, path = r.Method, r.URL.Path
		w.WriteHeader(http.StatusNoContent)
	}))
	c := localclient.NewWithBaseURL(srv.URL)
	if err := c.EndSession("claude"); err != nil {
		t.Fatalf("EndSession: %v", err)
	}
	srv.Close()
	if method != http.MethodDelete || path != "/local/sessions/claude" {
		t.Fatalf("request = %s %s, want DELETE /local/sessions/claude", method, path)
	}

	srv500 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer srv500.Close()
	if err := localclient.NewWithBaseURL(srv500.URL).EndSession("claude"); !errors.Is(err, localclient.ErrRequestFailed) {
		t.Fatalf("EndSession against 500 err = %v, want ErrRequestFailed", err)
	}
}

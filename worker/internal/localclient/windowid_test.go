package localclient_test

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
)

// captureBody runs a client call against a server that records the raw request body + path.
func captureBody(t *testing.T, respBody string, status int, call func(c *localclient.HTTPClient)) (path, body string) {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, err := io.ReadAll(r.Body)
		if err != nil {
			t.Errorf("read request body: %v", err)
		}
		path, body = r.URL.Path, string(raw)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write([]byte(respBody))
	}))
	defer srv.Close()
	call(localclient.NewWithBaseURL(srv.URL))
	return path, body
}

// CT-03 (client half): the create posts the window id alongside the cwd it already posted.
func TestClientStartPostsWindowId(t *testing.T) {
	_, body := captureBody(t, `{"name":"claude","state":"running","deliverable":true}`, http.StatusOK, func(c *localclient.HTTPClient) {
		if _, _, err := c.Start("/work/proj", "win-a", "", false); err != nil {
			t.Fatalf("Start: %v", err)
		}
	})
	var req localclient.StartRequest
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatalf("decode posted body %q: %v", body, err)
	}
	if req.WindowId != "win-a" || req.Cwd != "/work/proj" {
		t.Errorf("posted %+v, want cwd /work/proj + windowId win-a", req)
	}
}

// CT-26 (client half): the open route now posts a body carrying the window id — it used to post a
// nil body — while the session NAME stays in the path.
func TestClientOpenExistingPostsWindowIdBody(t *testing.T) {
	path, body := captureBody(t, `{"deliverable":true}`, http.StatusOK, func(c *localclient.HTTPClient) {
		if _, err := c.OpenExisting("claude-2", "win-a", ""); err != nil {
			t.Fatalf("OpenExisting: %v", err)
		}
	})
	if path != "/local/sessions/claude-2/open" {
		t.Errorf("path = %q, want /local/sessions/claude-2/open (the name stays in the PATH)", path)
	}
	var req localclient.OpenRequest
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatalf("decode posted body %q: %v", body, err)
	}
	if req.WindowId != "win-a" {
		t.Errorf("posted %+v, want windowId win-a", req)
	}
}

// An empty window id must serialise as an OMITTED field on both routes — never a literal "" a
// consumer could mistake for a real window.
func TestClientOmitsEmptyWindowId(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		_, body := captureBody(t, `{"name":"claude","state":"running","deliverable":false}`, http.StatusOK, func(c *localclient.HTTPClient) {
			if _, _, err := c.Start("/work/proj", "", "", false); err != nil {
				t.Fatalf("Start: %v", err)
			}
		})
		if strings.Contains(body, "windowId") {
			t.Errorf("posted %s, want no windowId key at all", body)
		}
	})
	t.Run("open-existing", func(t *testing.T) {
		_, body := captureBody(t, `{"deliverable":false}`, http.StatusOK, func(c *localclient.HTTPClient) {
			if _, err := c.OpenExisting("claude", "", ""); err != nil {
				t.Fatalf("OpenExisting: %v", err)
			}
		})
		if strings.TrimSpace(body) != "{}" {
			t.Errorf("posted %s, want {} (an empty window id is an omitted field)", body)
		}
	})
}

// CT-26: adding a body does not turn the unknown-name 404 into anything else — it still maps to the
// typed ErrNotFound the CLI branches on, with a window id on the request.
func TestClientOpenExistingNotFoundSurvivesWindowIdBody(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"type":"not-found","status":404,"title":"no session with that name"}`))
	}))
	defer srv.Close()

	c := localclient.NewWithBaseURL(srv.URL)
	if _, err := c.OpenExisting("nope", "win-a", ""); !errors.Is(err, localclient.ErrNotFound) {
		t.Fatalf("OpenExisting(unknown, win-a) err = %v, want localclient.ErrNotFound", err)
	}
}

package localclient_test

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
)

// V09/V10 (client half): both emitting routes post the launch id alongside the window id.
func TestClientPostsLaunchId(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		_, body := captureBody(t, `{"name":"claude","state":"running","deliverable":true}`, http.StatusOK, func(c *localclient.HTTPClient) {
			if _, _, err := c.Start("/work/proj", "win-a", "launch-1", false); err != nil {
				t.Fatalf("Start: %v", err)
			}
		})
		var req localclient.StartRequest
		if err := json.Unmarshal([]byte(body), &req); err != nil {
			t.Fatalf("decode posted body %q: %v", body, err)
		}
		if req.LaunchId != "launch-1" || req.WindowId != "win-a" || req.Cwd != "/work/proj" {
			t.Errorf("posted %+v, want cwd /work/proj + windowId win-a + launchId launch-1", req)
		}
	})

	t.Run("open-existing", func(t *testing.T) {
		_, body := captureBody(t, `{"deliverable":true}`, http.StatusOK, func(c *localclient.HTTPClient) {
			if _, err := c.OpenExisting("claude-2", "win-a", "launch-1"); err != nil {
				t.Fatalf("OpenExisting: %v", err)
			}
		})
		var req localclient.OpenRequest
		if err := json.Unmarshal([]byte(body), &req); err != nil {
			t.Fatalf("decode posted body %q: %v", body, err)
		}
		if req.LaunchId != "launch-1" || req.WindowId != "win-a" {
			t.Errorf("posted %+v, want windowId win-a + launchId launch-1", req)
		}
	})
}

// An empty launch id serialises as an OMITTED field on both routes — the invocation the extension
// did not launch posts exactly the body it posted before the channel existed.
func TestClientOmitsEmptyLaunchId(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		_, body := captureBody(t, `{"name":"claude","state":"running","deliverable":false}`, http.StatusOK, func(c *localclient.HTTPClient) {
			if _, _, err := c.Start("/work/proj", "win-a", "", false); err != nil {
				t.Fatalf("Start: %v", err)
			}
		})
		if strings.Contains(body, "launchId") {
			t.Errorf("posted %s, want no launchId key at all", body)
		}
	})
	t.Run("open-existing", func(t *testing.T) {
		_, body := captureBody(t, `{"deliverable":false}`, http.StatusOK, func(c *localclient.HTTPClient) {
			if _, err := c.OpenExisting("claude", "", ""); err != nil {
				t.Fatalf("OpenExisting: %v", err)
			}
		})
		if strings.TrimSpace(body) != "{}" {
			t.Errorf("posted %s, want {} (two empty ids are two omitted fields)", body)
		}
	})
}

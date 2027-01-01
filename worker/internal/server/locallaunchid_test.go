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
	"github.com/KubeCoderApp/KubeCoder/worker/internal/opensession"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
)

// V09/V10 (route half): both emitting routes carry the launch id through to the manager seam
// alongside the window id and the cwd they already carried.
func TestLocalRoutesForwardLaunchId(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude"}}
		rec := doBody(t, localHandler(fake), "POST", "/local/sessions", `{"cwd":"/work/proj","windowId":"win-a","launchId":"launch-1"}`)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200", rec.Code)
		}
		if len(fake.StartLaunchIds) != 1 || fake.StartLaunchIds[0] != "launch-1" {
			t.Errorf("Start launch ids = %v, want [launch-1]", fake.StartLaunchIds)
		}
		if len(fake.StartWindowIds) != 1 || fake.StartWindowIds[0] != "win-a" || fake.StartCwds[0] != "/work/proj" {
			t.Errorf("Start windowIds=%v cwds=%v, want the launch id to displace neither", fake.StartWindowIds, fake.StartCwds)
		}
	})

	t.Run("open-existing", func(t *testing.T) {
		fake := &internaltest.FakeSessions{OpenDeliverable: true}
		rec := doBody(t, localHandler(fake), "POST", "/local/sessions/claude-2/open", `{"windowId":"win-a","launchId":"launch-1"}`)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200", rec.Code)
		}
		if len(fake.OpenLaunchIds) != 1 || fake.OpenLaunchIds[0] != "launch-1" {
			t.Errorf("OpenExisting launch ids = %v, want [launch-1]", fake.OpenLaunchIds)
		}
		if len(fake.OpenCalls) != 1 || fake.OpenCalls[0] != "claude-2" || fake.OpenWindowIds[0] != "win-a" {
			t.Errorf("OpenExisting names=%v windowIds=%v, want the name from the PATH and win-a", fake.OpenCalls, fake.OpenWindowIds)
		}
	})

	// The forgiving decode covers the new field on the same terms as the window id: a body without one
	// — or a malformed one — reaches the seam with an EMPTY launch id, never a partial or invented one.
	t.Run("absent and malformed bodies yield an empty launch id", func(t *testing.T) {
		for name, body := range map[string]string{
			"absent body":    "",
			"empty object":   `{}`,
			"malformed json": `{"launchId":`,
			"wrong type":     `{"launchId":42}`,
		} {
			t.Run(name, func(t *testing.T) {
				fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude"}}
				if rec := doBody(t, localHandler(fake), "POST", "/local/sessions", body); rec.Code != http.StatusOK {
					t.Fatalf("create status = %d, want 200", rec.Code)
				}
				if len(fake.StartLaunchIds) != 1 || fake.StartLaunchIds[0] != "" {
					t.Errorf("Start launch ids = %v, want [\"\"]", fake.StartLaunchIds)
				}
				if rec := doBody(t, localHandler(fake), "POST", "/local/sessions/claude/open", body); rec.Code != http.StatusOK {
					t.Fatalf("open status = %d, want 200", rec.Code)
				}
				if len(fake.OpenLaunchIds) != 1 || fake.OpenLaunchIds[0] != "" {
					t.Errorf("OpenExisting launch ids = %v, want [\"\"]", fake.OpenLaunchIds)
				}
			})
		}
	})
}

// The bot / surface-③ path stays untouched: POST /sessions calls Sessions.Start with no launch id,
// and the wire SessionStartRequest gains no field for one — the bot has no VS Code panel.
func TestSurface3StartPassesNoLaunchId(t *testing.T) {
	fake := &internaltest.FakeSessions{OpResult: contracts.SessionOpResult{Name: "claude"}}
	rt := readyWith(internaltest.MakeRuntimeWith(defaultOpts(), fake))
	rec := doBodyToken(t, server.New(rt), "POST", "/sessions", authToken, `{"cwd":"/work/proj"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fake.StartLaunchIds) != 1 || fake.StartLaunchIds[0] != "" {
		t.Errorf("Start launch ids = %v, want [\"\"] (the bot has no VS Code panel)", fake.StartLaunchIds)
	}
}

// V12 (SSE half): the frame carries launchId alongside name, cwd and windowId when the signal has one.
func TestLocalEventsFrameCarriesLaunchId(t *testing.T) {
	rt, hub := openRuntime(&internaltest.FakeSessions{})
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp := connectOpenStream(t, srv.URL, ctx)
	defer resp.Body.Close()

	waitForOpenSubscribers(t, hub, 1)
	hub.Forward(opensession.Signal{Name: "claude-2", Cwd: "/work/proj", WindowId: "win-a", LaunchId: "launch-1"})

	frame := readDataFrame(t, resp.Body)
	var got struct {
		Name     string `json:"name"`
		Cwd      string `json:"cwd"`
		WindowId string `json:"windowId"`
		LaunchId string `json:"launchId"`
	}
	if err := json.Unmarshal([]byte(frame), &got); err != nil {
		t.Fatalf("decode open-session frame %q: %v", frame, err)
	}
	if got.Name != "claude-2" || got.Cwd != "/work/proj" || got.WindowId != "win-a" || got.LaunchId != "launch-1" {
		t.Errorf("frame decoded to %+v, want {claude-2,/work/proj,win-a,launch-1}", got)
	}
}

// V12: a signal with NO launch id frames byte-identically to the pre-launch-id shape — the field is
// ABSENT, so every existing consumer and every existing frame test is unaffected.
func TestLocalEventsFrameOmitsEmptyLaunchId(t *testing.T) {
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
	if want := `{"name":"claude-2","cwd":"/work/proj","windowId":"win-a"}`; frame != want {
		t.Errorf("frame = %s, want %s (the launch id must be ABSENT)", frame, want)
	}
	if strings.Contains(frame, "launchId") {
		t.Errorf("frame = %s, must not mention launchId at all", frame)
	}
}

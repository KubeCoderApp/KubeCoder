package server_test

import (
	"bufio"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/notify"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
)

// sseRuntime builds a ready runtime backed by a real notify.Hub so a Forward fans out to the SSE
// subscriber registered by the handler under test.
func sseRuntime(t *testing.T) (*runtime.Runtime, *notify.Hub) {
	t.Helper()
	hub := notify.New()
	rt := internaltest.MakeRuntimeWithNotifier(defaultOpts(), &internaltest.FakeSessions{}, hub)
	return readyWith(rt), hub
}

// TS-05-01: the SSE route with no Authorization header → 401 problem+json unauthenticated,
// identical to the rest of surface ③.
func TestNotificationsRequiresToken(t *testing.T) {
	rt, _ := sseRuntime(t)
	h := server.New(rt)
	rec := do(t, h, "GET", "/notifications", "")
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); ct != "application/problem+json" {
		t.Errorf("content-type = %q, want application/problem+json", ct)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != string(contracts.ProblemTypeUnauthenticated) {
		t.Errorf("problem type = %q, want unauthenticated", prob.Type)
	}
}

// TS-05-02: a wrong/malformed bearer token → 401 unauthenticated; no subscription registered.
func TestNotificationsRejectsWrongToken(t *testing.T) {
	rt, hub := sseRuntime(t)
	h := server.New(rt)
	rec := do(t, h, "GET", "/notifications", "wrong-token")
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != string(contracts.ProblemTypeUnauthenticated) {
		t.Errorf("problem type = %q, want unauthenticated", prob.Type)
	}
	if hub.SubscriberCount() != 0 {
		t.Errorf("subscriber count = %d, want 0 (rejected request must not subscribe)", hub.SubscriberCount())
	}
}

// TS-05-03 / TS-05-05: a valid-token subscriber receives a pushed forward as one SSE data: frame
// (content-type text/event-stream), proving the route lives on the surface-③ mux and is
// bearer-guarded.
func TestNotificationsDeliversForward(t *testing.T) {
	rt, hub := sseRuntime(t)
	srv := httptest.NewServer(server.New(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "GET", srv.URL+"/notifications", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+authToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("connect SSE: %v", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	if ct := resp.Header.Get("Content-Type"); ct != "text/event-stream" {
		t.Errorf("content-type = %q, want text/event-stream", ct)
	}

	// Wait until the handler has registered its subscriber, then forward.
	waitForSubscribers(t, hub, 1)
	msg := "ping"
	hub.Forward(contracts.AgentNotificationForward{
		EnvId:   rt.Config.Env.EnvId,
		Kind:    contracts.NotificationKindNotification,
		Message: &msg,
	})

	frame := readDataFrame(t, resp.Body)
	var got contracts.AgentNotificationForward
	if err := json.Unmarshal([]byte(frame), &got); err != nil {
		t.Fatalf("decode SSE frame %q: %v", frame, err)
	}
	if got.Kind != contracts.NotificationKindNotification || got.Message == nil || *got.Message != "ping" {
		t.Errorf("frame decoded to %+v, want notification/ping", got)
	}
}

// TS-05-04: when the client disconnects, the handler unregisters its subscriber from the hub; a
// later Forward is dropped (no panic, no leak).
func TestNotificationsUnsubscribesOnDisconnect(t *testing.T) {
	rt, hub := sseRuntime(t)
	srv := httptest.NewServer(server.New(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	req, err := http.NewRequestWithContext(ctx, "GET", srv.URL+"/notifications", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+authToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("connect SSE: %v", err)
	}

	waitForSubscribers(t, hub, 1)

	// Disconnect: cancel the request context and close the body.
	cancel()
	resp.Body.Close()

	waitForSubscribers(t, hub, 0)

	// A later forward with no subscriber is a safe no-op drop.
	msg := "after-disconnect"
	hub.Forward(contracts.AgentNotificationForward{
		EnvId:   rt.Config.Env.EnvId,
		Kind:    contracts.NotificationKindNotification,
		Message: &msg,
	})
}

// TS-02-01 (WK-01): a worker shutdown broadcast (hub.Shutdown) ends the parked SSE handler and it
// unsubscribes (SubscriberCount -> 0), WITHOUT the client disconnecting — the additive fourth
// select arm fires. This is the visible fix for the shutdown that never drained the stream.
func TestNotificationsDrainsOnShutdown(t *testing.T) {
	rt, hub := sseRuntime(t)
	srv := httptest.NewServer(server.New(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel() // the client stays connected; the drain is what ends the handler
	req, err := http.NewRequestWithContext(ctx, "GET", srv.URL+"/notifications", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+authToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("connect SSE: %v", err)
	}
	defer resp.Body.Close()

	waitForSubscribers(t, hub, 1)
	// No client-side disconnect — the worker broadcasts shutdown on the hub.
	hub.Shutdown()
	// The handler's shutdown arm fires: it returns and its deferred Unsubscribe runs.
	waitForSubscribers(t, hub, 0)
}

func waitForSubscribers(t *testing.T, hub *notify.Hub, want int) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if hub.SubscriberCount() == want {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("subscriber count did not reach %d (is %d)", want, hub.SubscriberCount())
}

// readDataFrame reads SSE lines until a `data:` line, skipping keepalive comments, and returns
// the payload after `data: `.
func readDataFrame(t *testing.T, body interface{ Read([]byte) (int, error) }) string {
	t.Helper()
	reader := bufio.NewReader(body)
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("read SSE line: %v", err)
		}
		line = strings.TrimRight(line, "\n")
		if strings.HasPrefix(line, "data: ") {
			return strings.TrimPrefix(line, "data: ")
		}
	}
	t.Fatal("no data: frame received within deadline")
	return ""
}

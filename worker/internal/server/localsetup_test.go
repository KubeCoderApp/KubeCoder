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

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/server"
	"github.com/pvginkel/KubeCoder/worker/internal/setupprogress"
)

const (
	setupEventsPath = "/local/setup/events"
	// finalAckPath is the surface-③ route the controller acknowledges a cached final setup status on.
	finalAckPath = "/setup/final-ack"
)

// failedSetup is the advisory sequence's terminal status for an env whose setup: command failed.
func failedSetup() *contracts.SetupStatus {
	return &contracts.SetupStatus{
		Overall: contracts.SetupStepStatusFailed,
		Steps: []contracts.SetupStep{
			{Name: "apt-update", Command: "apt-get update", Status: contracts.SetupStepStatusSucceeded},
			{Name: "setup-1", Command: "make build", Status: contracts.SetupStepStatusFailed, OutputTail: "boom"},
		},
	}
}

// connectSetupStream dials the setup-progress SSE route against a running server and asserts the
// stream headers, returning the response plus a persistent reader (one reader per connection: two
// consecutive frames must be read from the same buffer).
func connectSetupStream(t *testing.T, baseURL string, ctx context.Context) (*http.Response, *bufio.Reader) {
	t.Helper()
	req, err := http.NewRequestWithContext(ctx, "GET", baseURL+setupEventsPath, nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("connect setup-progress SSE: %v", err)
	}
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	if ct := resp.Header.Get("Content-Type"); ct != "text/event-stream" {
		t.Errorf("content-type = %q, want text/event-stream", ct)
	}
	return resp, bufio.NewReader(resp.Body)
}

// readPhaseFrame reads SSE lines off the connection's own reader until a data: frame arrives and
// returns the phase it carries, asserting the EXACT field name.
func readPhaseFrame(t *testing.T, reader *bufio.Reader) setupprogress.Phase {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("read SSE line: %v", err)
		}
		line = strings.TrimRight(line, "\n")
		if !strings.HasPrefix(line, "data: ") {
			continue
		}
		var got struct {
			Phase setupprogress.Phase `json:"phase"`
		}
		payload := strings.TrimPrefix(line, "data: ")
		if err := json.Unmarshal([]byte(payload), &got); err != nil {
			t.Fatalf("decode setup-progress frame %q: %v", payload, err)
		}
		if got.Phase == "" {
			t.Fatalf("frame %q carries no phase", payload)
		}
		return got.Phase
	}
	t.Fatal("no data: frame received within deadline")
	return ""
}

// waitForSetupSubscribers blocks until the setup-progress hub reaches the wanted subscriber count.
func waitForSetupSubscribers(t *testing.T, rt *runtime.Runtime, want int) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if rt.SetupProgress.SubscriberCount() == want {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("setup-progress subscriber count did not reach %d (is %d)", want, rt.SetupProgress.SubscriberCount())
}

// TS-155-01: the stream's FIRST frame is the current level, on an unauthenticated request — a
// subscriber that connects while advisory setup is still running is told so.
func TestLocalSetupEventsOpensWithRunning(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	internaltest.SeedSetupStatus(rt, &contracts.SetupStatus{Overall: contracts.SetupStepStatusRunning})
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp, reader := connectSetupStream(t, srv.URL, ctx) // no Authorization header set
	defer resp.Body.Close()

	if got := readPhaseFrame(t, reader); got != setupprogress.PhaseRunning {
		t.Errorf("first frame phase = %q, want running", got)
	}
}

// TS-160-04 (V22, successor to TS-155-02): the connected subscriber learns setup is over only once
// the controller has ACKNOWLEDGED holding the sequence's final status — the ack is what flips the
// level, so the read this frame triggers finds the failure already in the controller's projection.
func TestLocalSetupEventsFinishesWhenControllerAcks(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	internaltest.SeedFinalSetupStatus(rt, failedSetup())
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp, reader := connectSetupStream(t, srv.URL, ctx)
	defer resp.Body.Close()

	// The sequence has finished, but the controller has not acknowledged yet: still running.
	// Reading that frame is also the settle point: the subscriber is registered.
	if got := readPhaseFrame(t, reader); got != setupprogress.PhaseRunning {
		t.Fatalf("first frame phase = %q, want running (the controller has not acked yet)", got)
	}

	// The controller's POST /setup/final-ack is the moment.
	if rec := do(t, server.New(rt), "POST", finalAckPath, authToken); rec.Code != http.StatusNoContent {
		t.Fatalf("POST %s = %d, want 204", finalAckPath, rec.Code)
	}

	if got := readPhaseFrame(t, reader); got != setupprogress.PhaseFinished {
		t.Errorf("frame after the controller's ack = %q, want finished", got)
	}
}

// TS-160-05 (V21, successor to TS-155-03): a client that connects AFTER all of that already happened
// still learns it — the stream opens on `finished`, so nothing sequences VS Code's activation
// against the setup goroutines.
func TestLocalSetupEventsLateSubscriberOpensWithFinished(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	internaltest.SeedFinalSetupStatus(rt, failedSetup())
	if rec := do(t, server.New(rt), "POST", finalAckPath, authToken); rec.Code != http.StatusNoContent {
		t.Fatalf("POST %s = %d, want 204", finalAckPath, rec.Code)
	}
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp, reader := connectSetupStream(t, srv.URL, ctx)
	defer resp.Body.Close()

	if got := readPhaseFrame(t, reader); got != setupprogress.PhaseFinished {
		t.Errorf("first frame phase for a late subscriber = %q, want finished", got)
	}
}

// TS-160-06 (successor to TS-155-04): a /status pull leaves the level running whatever it carries —
// the handler flips nothing at all now — and reports `setupFinal` false for a sequence still
// working through its steps, however `overall` reads in the gaps between them.
func TestStatusWithUnfinishedSetupReportsNotFinalAndLeavesLevelRunning(t *testing.T) {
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
		var body contracts.WorkerStatus
		decode(t, rec, &body)
		if body.SetupFinal {
			t.Errorf("setupFinal for an unfinished %q status = true, want false", overall)
		}
		if got := rt.SetupProgress.Phase(); got != setupprogress.PhaseRunning {
			t.Errorf("phase after serving an unfinished %q status = %q, want running", overall, got)
		}
	}
}

// TS-160-07 (successor to TS-155-05): with the sequence finished and the controller having pulled
// the final status, the level still stays running until the ack lands — the gate is the controller
// holding the status, not the sequence having ended and not the response having been written.
func TestUnackedFinalSetupLeavesLevelRunning(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	internaltest.SeedFinalSetupStatus(rt, failedSetup())
	if got := rt.SetupProgress.Phase(); got != setupprogress.PhaseRunning {
		t.Errorf("phase with no pull at all = %q, want running", got)
	}
	rec := do(t, server.New(rt), "GET", "/status", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /status = %d, want 200", rec.Code)
	}
	var body contracts.WorkerStatus
	decode(t, rec, &body)
	if !body.SetupFinal {
		t.Errorf("setupFinal for the sequence's last status = false, want true")
	}
	if got := rt.SetupProgress.Phase(); got != setupprogress.PhaseRunning {
		t.Errorf("phase after an unacknowledged pull = %q, want running", got)
	}
}

// TS-155-06: the /status response still carries the setup block it always did — one of the
// invariants this slice leaves untouched.
func TestStatusStillCarriesFinalSetupBlock(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	internaltest.SeedFinalSetupStatus(rt, failedSetup())
	rec := do(t, server.New(rt), "GET", "/status", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /status = %d, want 200", rec.Code)
	}
	var body contracts.WorkerStatus
	decode(t, rec, &body)
	if body.Setup == nil || body.Setup.Overall != contracts.SetupStepStatusFailed || len(body.Setup.Steps) != 2 {
		t.Fatalf("setup block = %+v, want the failed two-step status", body.Setup)
	}
}

// TS-160-08: the ack route is the controller's alone — 401 without the per-env control token, and
// absent from the localhost mux with or without one, so an in-pod client cannot flip the level for
// itself (the shape TS-155-07 pins for the stream, from the other side).
func TestFinalAckIsControllerOnly(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	if rec := do(t, server.New(rt), "POST", finalAckPath, ""); rec.Code != http.StatusUnauthorized {
		t.Errorf("POST %s with no token = %d, want 401", finalAckPath, rec.Code)
	}
	for _, token := range []string{authToken, ""} {
		if rec := do(t, server.NewLocal(rt), "POST", finalAckPath, token); rec.Code != http.StatusNotFound {
			t.Errorf("POST %s on the localhost mux (token %q) = %d, want 404 (not mounted)", finalAckPath, token, rec.Code)
		}
	}
	if got := rt.SetupProgress.Phase(); got != setupprogress.PhaseRunning {
		t.Errorf("phase after only rejected acks = %q, want running", got)
	}
}

// TS-160-09: the ack is idempotent — the controller re-acks on every later pull of a final status,
// and each repeat answers 204 without a second transition.
func TestFinalAckIsIdempotent(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	internaltest.SeedFinalSetupStatus(rt, failedSetup())
	h := server.New(rt)
	for i := 0; i < 3; i++ {
		if rec := do(t, h, "POST", finalAckPath, authToken); rec.Code != http.StatusNoContent {
			t.Fatalf("ack %d = %d, want 204", i, rec.Code)
		}
		if got := rt.SetupProgress.Phase(); got != setupprogress.PhaseFinished {
			t.Fatalf("phase after ack %d = %q, want finished", i, got)
		}
	}
}

// TS-155-07 (V23): the route is mounted ONLY on the localhost mux — a request against the surface-③
// pod-IP mux is 404, with or without the token (the bind is the boundary, WK-01).
func TestSetupEventsRouteAbsentOnSurface3(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	for _, token := range []string{authToken, ""} {
		rec := do(t, server.New(rt), "GET", setupEventsPath, token)
		if rec.Code != http.StatusNotFound {
			t.Fatalf("%s on the surface-③ mux (token %q) = %d, want 404 (not mounted)", setupEventsPath, token, rec.Code)
		}
	}
}

// TS-155-08: on client disconnect (request ctx cancelled) the handler unsubscribes.
func TestLocalSetupEventsUnsubscribesOnDisconnect(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	resp, _ := connectSetupStream(t, srv.URL, ctx)

	waitForSetupSubscribers(t, rt, 1)
	cancel()
	resp.Body.Close()
	waitForSetupSubscribers(t, rt, 0)
}

// TS-155-09: a worker shutdown broadcast ends the parked handler and it unsubscribes, WITHOUT the
// client disconnecting — the drain graceful shutdown depends on (parity with the other two streams).
func TestLocalSetupEventsDrainsOnShutdown(t *testing.T) {
	rt := readyRuntime(defaultOpts())
	srv := httptest.NewServer(server.NewLocal(rt))
	defer srv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	resp, _ := connectSetupStream(t, srv.URL, ctx)
	defer resp.Body.Close()

	waitForSetupSubscribers(t, rt, 1)
	rt.SetupProgress.Shutdown()
	waitForSetupSubscribers(t, rt, 0)
}

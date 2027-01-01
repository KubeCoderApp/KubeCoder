package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/mcp"
)

// drainBound bounds every wait in this file. It sits well under shutdownTimeout — the deadline
// gracefulShutdown gives the real listener — so a listener that does NOT drain fails here as a
// named assertion rather than parking the test binary until go test's own timeout.
const drainBound = 5 * time.Second

// TS-P8 (R4/WK-03): the go-sdk's standing GET — the stream the in-pod Claude holds open for its
// whole session — ends as soon as the MCP listener's base context is cancelled, and the graceful
// Shutdown then completes well inside its deadline. This drives the REAL SDK handler over loopback
// httptest with exactly the production wiring: newMCPServer's server and the cancel it returns,
// which is what drain() fires before the Shutdowns. A go-sdk bump that changes hangResponse's
// cancellation semantics therefore fails here, not in a pod that takes 10s longer to die.
func TestMCPStandingGETDrainsOnBaseContextCancel(t *testing.T) {
	handler, err := mcp.NewHandler(internaltest.MakeRuntime(internaltest.SettingsOpts{}))
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}
	mcpSrv, stopStreams := newMCPServer(handler)

	hs := httptest.NewUnstartedServer(mcpSrv.Handler)
	hs.Config.BaseContext = mcpSrv.BaseContext
	hs.Start()
	t.Cleanup(hs.Close)

	// The GET carries its own cancellable context so a FAILING run tears the parked request down
	// from the client side: httptest's Close waits for outstanding requests, so a handler left
	// parked by a broken drain would turn an assertion failure into a hung binary. Registered after
	// hs.Close, hence run before it.
	getCtx, cancelGet := context.WithCancel(context.Background())
	t.Cleanup(cancelGet)

	client := &http.Client{}
	endpoint := hs.URL + mcp.MCPPath
	sessionID, protocolVersion := mcpInitialize(t, client, endpoint)

	req, err := http.NewRequestWithContext(getCtx, http.MethodGet, endpoint, nil)
	if err != nil {
		t.Fatalf("building the standing GET: %v", err)
	}
	req.Header.Set("Accept", "text/event-stream")
	req.Header.Set("Mcp-Session-Id", sessionID)
	req.Header.Set("MCP-Protocol-Version", protocolVersion)
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("standing GET: %v", err)
	}
	defer resp.Body.Close()

	// The SDK flushes 200 + the event-stream content type immediately before it parks (its
	// standalone stream may receive nothing for a long time), so these two headers are the evidence
	// that the request under test really is sitting in hangResponse.
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		t.Fatalf("standing GET status = %d (%s), want 200 — the request never reached the SDK's hanging response",
			resp.StatusCode, strings.TrimSpace(string(body)))
	}
	if ct := resp.Header.Get("Content-Type"); ct != "text/event-stream" {
		t.Fatalf("standing GET Content-Type = %q, want text/event-stream", ct)
	}

	ended := make(chan error, 1)
	go func() {
		_, copyErr := io.Copy(io.Discard, resp.Body)
		ended <- copyErr
	}()
	select {
	case endErr := <-ended:
		t.Fatalf("the standing GET ended (%v) before anything cancelled it — the drain assertion below would be vacuous", endErr)
	default:
	}

	// What drain() fires in production, ahead of the three graceful Shutdowns.
	stopStreams()

	select {
	case endErr := <-ended:
		if endErr != nil {
			t.Fatalf("reading the standing GET to its end: %v", endErr)
		}
	case <-time.After(drainBound):
		t.Fatalf("the standing GET was still parked %s after the MCP listener's streams were cancelled", drainBound)
	}

	// The listener itself then drains, through the production helper with its real deadline.
	shutdown := make(chan struct{})
	go func() {
		gracefulShutdown(hs.Config, "mcp graceful shutdown error")
		close(shutdown)
	}()
	select {
	case <-shutdown:
	case <-time.After(drainBound):
		t.Fatalf("the MCP listener's graceful Shutdown had not returned %s after the drain", drainBound)
	}
}

// mcpInitialize performs the real MCP initialize handshake against the SDK handler at endpoint and
// returns the session id the server assigned plus the protocol version it negotiated (echoed back
// on every later request, as the spec requires). The handshake is raw HTTP rather than the SDK
// client so the standing GET under test is the one this test opens and observes itself — the SDK
// client opens its own standalone stream and silently reconnects it.
func mcpInitialize(t *testing.T, client *http.Client, endpoint string) (sessionID, protocolVersion string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), drainBound)
	defer cancel()

	const initialize = `{"jsonrpc":"2.0","id":1,"method":"initialize","params":` +
		`{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"worker-drain-test","version":"1"}}}`
	resp := mcpPost(t, ctx, client, endpoint, "", "", initialize)
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("initialize status = %d, want 200", resp.StatusCode)
	}
	sessionID = resp.Header.Get("Mcp-Session-Id")
	if sessionID == "" {
		t.Fatal("initialize returned no Mcp-Session-Id header — a standing GET has no session to attach to")
	}
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("reading the initialize response: %v", err)
	}
	var msg struct {
		Result struct {
			ProtocolVersion string `json:"protocolVersion"`
		} `json:"result"`
	}
	if err := json.Unmarshal(sseData(t, raw), &msg); err != nil {
		t.Fatalf("decoding the initialize result %q: %v", raw, err)
	}
	if msg.Result.ProtocolVersion == "" {
		t.Fatalf("initialize negotiated no protocolVersion: %s", raw)
	}

	initialized := mcpPost(t, ctx, client, endpoint, sessionID, msg.Result.ProtocolVersion,
		`{"jsonrpc":"2.0","method":"notifications/initialized"}`)
	defer initialized.Body.Close()
	if initialized.StatusCode != http.StatusAccepted {
		t.Fatalf("notifications/initialized status = %d, want 202", initialized.StatusCode)
	}
	return sessionID, msg.Result.ProtocolVersion
}

// mcpPost sends one JSON-RPC body to the Streamable HTTP endpoint with the headers the transport
// requires, under ctx so a hung request fails as an error instead of parking the binary.
func mcpPost(t *testing.T, ctx context.Context, client *http.Client, endpoint, sessionID, protocolVersion, body string) *http.Response {
	t.Helper()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, strings.NewReader(body))
	if err != nil {
		t.Fatalf("building the POST %s: %v", body, err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	if sessionID != "" {
		req.Header.Set("Mcp-Session-Id", sessionID)
	}
	if protocolVersion != "" {
		req.Header.Set("MCP-Protocol-Version", protocolVersion)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("POST %s: %v", body, err)
	}
	return resp
}

// sseData returns the payload of the first `data:` line in an event-stream frame.
func sseData(t *testing.T, raw []byte) []byte {
	t.Helper()
	for _, line := range strings.Split(string(raw), "\n") {
		if data, ok := strings.CutPrefix(strings.TrimSuffix(line, "\r"), "data: "); ok {
			return []byte(data)
		}
	}
	t.Fatalf("no SSE data line in %q", raw)
	return nil
}

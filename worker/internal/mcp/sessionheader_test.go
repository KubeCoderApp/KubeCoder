package mcp

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	mcpsdk "github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// headerRoundTripper injects the header set it currently holds on every outbound request — the
// sandbox stand-in for Claude's ${KUBECODER_SESSION_NAME:-} expansion onto the per-request header
// (the real expansion happens in the live pod only). Faking it at the transport boundary drives
// the header through the real Streamable HTTP transport into a handler's req.Extra.Header. The set
// is swappable mid-session so a test can send one value on the requests that open the MCP session
// and another on the tool call that follows.
type headerRoundTripper struct {
	mu     sync.Mutex
	header http.Header
	base   http.RoundTripper
}

func (rt *headerRoundTripper) set(h http.Header) {
	rt.mu.Lock()
	defer rt.mu.Unlock()
	rt.header = h
}

func (rt *headerRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	rt.mu.Lock()
	for k, vs := range rt.header {
		for _, v := range vs {
			req.Header.Set(k, v)
		}
	}
	rt.mu.Unlock()
	return rt.base.RoundTrip(req)
}

// sessionHeader builds the one-header set the registration produces, with value v.
func sessionHeader(v string) http.Header {
	return http.Header{HeaderSessionName: []string{v}}
}

// probeSessionName serves a test-only tool whose handler answers with what callingSessionName
// reads off the tool call's OWN request, and calls it over the real Streamable HTTP transport.
// openHeader rides the requests that open the MCP session, callHeader the tool call after it, so a
// read that captured the session-opening request rather than the call answers with openHeader.
func probeSessionName(t *testing.T, openHeader, callHeader http.Header) string {
	t.Helper()

	var mu sync.Mutex
	var got string

	srv := mcpsdk.NewServer(&mcpsdk.Implementation{Name: "probe", Version: "1"}, nil)
	srv.AddTool(&mcpsdk.Tool{
		Name:        "probe",
		Description: "records the calling session name",
		InputSchema: json.RawMessage(`{"type":"object"}`),
	}, func(_ context.Context, req *mcpsdk.CallToolRequest) (*mcpsdk.CallToolResult, error) {
		mu.Lock()
		got = callingSessionName(req)
		mu.Unlock()
		return toolOK("recorded"), nil
	})

	httpSrv := httptest.NewServer(mcpsdk.NewStreamableHTTPHandler(func(*http.Request) *mcpsdk.Server { return srv }, nil))
	t.Cleanup(httpSrv.Close)

	hrt := &headerRoundTripper{header: openHeader, base: http.DefaultTransport}
	transport := &mcpsdk.StreamableClientTransport{
		Endpoint:   httpSrv.URL,
		HTTPClient: &http.Client{Transport: hrt},
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	cs, err := mcpsdk.NewClient(&mcpsdk.Implementation{Name: "test", Version: "1"}, nil).Connect(ctx, transport, nil)
	if err != nil {
		t.Fatalf("client.Connect: %v", err)
	}
	defer func() { _ = cs.Close() }()

	hrt.set(callHeader)
	if _, err := cs.CallTool(ctx, &mcpsdk.CallToolParams{Name: "probe", Arguments: map[string]any{}}); err != nil {
		t.Fatalf("CallTool(probe): %v", err)
	}

	mu.Lock()
	defer mu.Unlock()
	return got
}

// V13/V15 support: the identity header reaches a tool handler through the real Streamable HTTP
// transport, and every shape that is not a session reads as no session — never as a session of
// that name. The unexpanded literal is the registration's own value passed through verbatim: it
// must land on "" so a caller can never be taken for a session called ${KUBECODER_SESSION_NAME}.
func TestCallingSessionNameReadsTheToolCallsOwnHeader(t *testing.T) {
	unexpanded := "${" + session.EnvVarSessionName + ":-}"
	cases := []struct {
		name   string
		header http.Header
		want   string
	}{
		{"named", sessionHeader("claude-2"), "claude-2"},
		{"absent", http.Header{}, ""},
		{"empty", sessionHeader(""), ""},
		{"whitespace", sessionHeader("  \t "), ""},
		{"unexpanded with default", sessionHeader(unexpanded), ""},
		{"unexpanded without default", sessionHeader("${" + session.EnvVarSessionName + "}"), ""},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := probeSessionName(t, c.header, c.header); got != c.want {
				t.Errorf("callingSessionName = %q, want %q", got, c.want)
			}
		})
	}
}

// The read is per REQUEST, not per MCP session: a handler that captured the header of the POST
// that opened the session would answer with the stale name for every later tool call. The two
// requests carry different names here, and the tool call's own name is the answer.
func TestCallingSessionNameIsPerRequestNotPerSession(t *testing.T) {
	if got := probeSessionName(t, sessionHeader("claude-opened-the-session"), sessionHeader("claude-2")); got != "claude-2" {
		t.Errorf("callingSessionName = %q, want the tool call's own header %q", got, "claude-2")
	}
}

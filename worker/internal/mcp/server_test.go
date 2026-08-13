package mcp

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sort"
	"strings"
	"testing"
	"time"

	mcpsdk "github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
)

// headerRoundTripper injects a fixed set of headers on every outbound request — the sandbox
// stand-in for Claude's ${KUBECODER_SESSION_NAME:-} expansion onto the per-request header (the
// real expansion is LV-only). Faking it at the transport boundary drives the header through the
// real Streamable HTTP transport to the handler's req.Extra.Header.
type headerRoundTripper struct {
	header http.Header
	base   http.RoundTripper
}

func (rt *headerRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	for k, vs := range rt.header {
		for _, v := range vs {
			req.Header.Set(k, v)
		}
	}
	return rt.base.RoundTrip(req)
}

// connect builds the MCP server for rt, serves its Streamable HTTP handler on an httptest
// server, and returns a connected MCP client session. Any extra headers are injected on every
// client request (faking the calling-session header).
func connect(t *testing.T, rt *runtime.Runtime, headers http.Header) *mcpsdk.ClientSession {
	t.Helper()
	handler, err := NewHandler(rt)
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)

	httpClient := &http.Client{Transport: &headerRoundTripper{header: headers, base: http.DefaultTransport}}
	transport := &mcpsdk.StreamableClientTransport{Endpoint: srv.URL, HTTPClient: httpClient}

	client := mcpsdk.NewClient(&mcpsdk.Implementation{Name: "test", Version: "1"}, nil)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	t.Cleanup(cancel)
	cs, err := client.Connect(ctx, transport, nil)
	if err != nil {
		t.Fatalf("client.Connect: %v", err)
	}
	t.Cleanup(func() { _ = cs.Close() })
	return cs
}

func wiredRuntime(t *testing.T) (*runtime.Runtime, *internaltest.FakeNotifier) {
	t.Helper()
	fn := internaltest.NewFakeNotifier()
	rt := internaltest.MakeRuntimeWithNotifier(internaltest.SettingsOpts{}, &internaltest.FakeSessions{}, fn)
	return rt, fn
}

func callTool(t *testing.T, cs *mcpsdk.ClientSession, name string, args any) *mcpsdk.CallToolResult {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	res, err := cs.CallTool(ctx, &mcpsdk.CallToolParams{Name: name, Arguments: args})
	if err != nil {
		t.Fatalf("CallTool(%s): %v", name, err)
	}
	return res
}

// resultText concatenates a tool result's text content (for asserting the undelivered result's
// retry message).
func resultText(res *mcpsdk.CallToolResult) string {
	var b strings.Builder
	for _, c := range res.Content {
		if tc, ok := c.(*mcpsdk.TextContent); ok {
			b.WriteString(tc.Text)
		}
	}
	return b.String()
}

// assertUndeliveredReadsHonestly is V10 on both tools' undelivered answers: the model is told the
// delivery did not happen and to retry, in words naming none of the machinery that decided it.
func assertUndeliveredReadsHonestly(t *testing.T, text string) {
	t.Helper()
	if !strings.Contains(text, "retry") {
		t.Errorf("undelivered result should tell the agent to retry: %q", text)
	}
	for _, mechanism := range []string{"subscriber", "controller", "forward", "hub", "fan-out", "buffer"} {
		if strings.Contains(text, mechanism) {
			t.Errorf("undelivered result = %q, must not name the internal %q", text, mechanism)
		}
	}
}

// TS-01-01 / TS-01-02 / CN-01: the advertised tools are exactly the two canonical defs, with
// name/description/argument-schema structurally equal to the tool-definition bytes imported from
// the contracts package (parsed, not re-typed). The defs are parsed straight from
// contracts.ToolDefsJSON, directly tying the MCP surface to the canonical contracts export rather
// than only transitively through the parseToolDefs seam.
func TestAdvertisedToolsMatchContractsDefs(t *testing.T) {
	rt, _ := wiredRuntime(t)
	cs := connect(t, rt, nil)

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	res, err := cs.ListTools(ctx, nil)
	if err != nil {
		t.Fatalf("ListTools: %v", err)
	}

	// Parse the defs directly from the canonical contracts export, so this test fails if the MCP
	// surface ever stops being sourced from contracts.ToolDefsJSON.
	var defs []toolDef
	if err := json.Unmarshal(contracts.ToolDefsJSON, &defs); err != nil {
		t.Fatalf("unmarshal contracts.ToolDefsJSON: %v", err)
	}

	// The bytes the package parses must be exactly the imported canonical bytes.
	parsed, err := parseToolDefs()
	if err != nil {
		t.Fatalf("parseToolDefs: %v", err)
	}
	if !reflect.DeepEqual(parsed, defs) {
		t.Fatalf("parseToolDefs() = %v, want defs parsed from contracts.ToolDefsJSON %v", parsed, defs)
	}

	if len(res.Tools) != len(defs) || len(defs) != 2 {
		t.Fatalf("advertised %d tools, want %d == 2", len(res.Tools), len(defs))
	}

	gotNames := make([]string, 0, len(res.Tools))
	for _, tl := range res.Tools {
		gotNames = append(gotNames, tl.Name)
	}
	sort.Strings(gotNames)
	want := []string{"clear", "notification"}
	if !reflect.DeepEqual(gotNames, want) {
		t.Fatalf("advertised names = %v, want %v", gotNames, want)
	}

	byName := map[string]*mcpsdk.Tool{}
	for _, tl := range res.Tools {
		byName[tl.Name] = tl
	}
	for _, d := range defs {
		tl, ok := byName[d.Name]
		if !ok {
			t.Fatalf("tool %q not advertised", d.Name)
		}
		if tl.Description != d.Description {
			t.Errorf("tool %q description = %q, want %q", d.Name, tl.Description, d.Description)
		}
		// The advertised input schema must be structurally equal to the canonical argumentSchema.
		var wantSchema, gotSchema any
		if err := json.Unmarshal(d.ArgumentSchema, &wantSchema); err != nil {
			t.Fatalf("unmarshal canonical schema for %q: %v", d.Name, err)
		}
		gotRaw, err := json.Marshal(tl.InputSchema)
		if err != nil {
			t.Fatalf("marshal advertised schema for %q: %v", d.Name, err)
		}
		if err := json.Unmarshal(gotRaw, &gotSchema); err != nil {
			t.Fatalf("unmarshal advertised schema for %q: %v", d.Name, err)
		}
		if !reflect.DeepEqual(gotSchema, wantSchema) {
			t.Errorf("tool %q schema = %v, want %v", d.Name, gotSchema, wantSchema)
		}
	}
}

// TS-07-01: notification forwards {kind:notification, envId, message} and, with a subscriber
// present, returns success (delivered); the message body is carried verbatim and sessionName stays nil.
func TestNotificationForwards(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fn.Subscribe() // a controller subscriber is connected -> delivered -> success
	cs := connect(t, rt, nil)

	res := callTool(t, cs, "notification", map[string]any{"message": "hi <b>there</b>"})
	if res.IsError {
		t.Fatalf("notification returned IsError, want success (subscriber present): %+v", res)
	}

	forwards := fn.ForwardsSnapshot()
	if len(forwards) != 1 {
		t.Fatalf("forwards = %d, want 1", len(forwards))
	}
	f := forwards[0]
	if f.Kind != contracts.NotificationKindNotification {
		t.Errorf("kind = %q, want notification", f.Kind)
	}
	if f.EnvId != rt.Config.Env.EnvId {
		t.Errorf("envId = %q, want %q", f.EnvId, rt.Config.Env.EnvId)
	}
	if f.Message == nil || *f.Message != "hi <b>there</b>" {
		t.Errorf("message = %v, want %q", f.Message, "hi <b>there</b>")
	}
	if f.SessionName != nil {
		t.Errorf("sessionName = %v, want nil", f.SessionName)
	}
}

// TS-07-02 (WK-09): notification with ZERO subscribers returns an HONEST IsError telling the agent
// delivery did not happen / to retry — but the forward is STILL attempted best-effort (one recorded).
func TestNotificationUndeliveredNoSubscriber(t *testing.T) {
	rt, fn := wiredRuntime(t)
	cs := connect(t, rt, nil) // no subscriber connected

	res := callTool(t, cs, "notification", map[string]any{"message": "still forwarded"})
	if !res.IsError {
		t.Fatalf("notification with no subscriber returned success, want IsError (undelivered)")
	}
	assertUndeliveredReadsHonestly(t, resultText(res))
	if got := len(fn.ForwardsSnapshot()); got != 1 {
		t.Errorf("forwards = %d, want 1 (forward still attempted best-effort even undelivered)", got)
	}
}

// fillSubscriber enqueues into ch until its buffer is full, so the next fan-out must drop for it.
// It writes straight to the channel rather than through the fake, leaving the recorded Forwards
// (and so the "the forward was still attempted" assertions) untouched.
func fillSubscriber(t *testing.T, ch chan contracts.AgentNotificationForward) {
	t.Helper()
	for {
		select {
		case ch <- contracts.AgentNotificationForward{}:
		default:
			return
		}
	}
}

// V01/V03: a LONE subscriber whose buffer is full is undelivered too — notification returns the
// same honest "…retry" tool error as no subscriber at all, because the answer is the fan-out's own
// count and not a subscriber-count read that a connected-but-full subscriber satisfies. The forward
// is still attempted best-effort.
func TestNotificationUndeliveredFullSubscriberBuffer(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fillSubscriber(t, fn.Subscribe())
	cs := connect(t, rt, nil)

	res := callTool(t, cs, "notification", map[string]any{"message": "into a full buffer"})
	if !res.IsError {
		t.Fatalf("notification into a full subscriber buffer returned success, want IsError (undelivered)")
	}
	assertUndeliveredReadsHonestly(t, resultText(res))
	if got := len(fn.ForwardsSnapshot()); got != 1 {
		t.Errorf("forwards = %d, want 1 (forward still attempted best-effort even undelivered)", got)
	}
}

// V01: a MIXED fan-out is a delivery — one subscriber's buffer is full, another has room, and
// notification reports success because the value reached someone.
func TestNotificationDeliveredMixedFanOut(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fillSubscriber(t, fn.Subscribe())
	open := fn.Subscribe()
	cs := connect(t, rt, nil)

	res := callTool(t, cs, "notification", map[string]any{"message": "one taker is enough"})
	if res.IsError {
		t.Fatalf("notification returned IsError, want success (one subscriber had room): %+v", res)
	}
	select {
	case got := <-open:
		if got.Message == nil || *got.Message != "one taker is enough" {
			t.Errorf("subscriber with room got %+v, want the forwarded message", got)
		}
	default:
		t.Error("the subscriber with room received nothing")
	}
}

// TS-02-03: notification does not require the session header — it succeeds without it (a subscriber
// is connected so the delivered path returns success; the point is the missing header is not an error).
func TestNotificationDoesNotRequireSessionHeader(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fn.Subscribe()            // subscriber present so the success assertion holds
	cs := connect(t, rt, nil) // no header injected

	res := callTool(t, cs, "notification", map[string]any{"message": "no header needed"})
	if res.IsError {
		t.Fatalf("notification returned IsError without the session header, want success")
	}
	if got := len(fn.ForwardsSnapshot()); got != 1 {
		t.Errorf("forwards = %d, want 1", got)
	}
}

// TS-02-04: notification with a missing / empty / whitespace-only message returns a tool error
// and forwards nothing (handler-side validation — the served schema is not auto-enforced).
func TestNotificationMissingOrEmptyMessageErrors(t *testing.T) {
	cases := []struct {
		name string
		args any
	}{
		{"missing", map[string]any{}},
		{"empty", map[string]any{"message": ""}},
		{"whitespace", map[string]any{"message": "   \t \n"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			rt, fn := wiredRuntime(t)
			cs := connect(t, rt, nil)

			res := callTool(t, cs, "notification", c.args)
			if !res.IsError {
				t.Errorf("notification(%v) returned success, want a tool error", c.args)
			}
			if got := len(fn.ForwardsSnapshot()); got != 0 {
				t.Errorf("forwards = %d, want 0 on invalid message", got)
			}
		})
	}
}

// TS-07-03: clear forwards {kind:clear, envId, sessionName} read from the per-request header (under
// the shared HeaderSessionName constant) and, with a subscriber present, returns success; message
// stays nil.
func TestClearForwardsSessionFromHeader(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fn.Subscribe() // a controller subscriber is connected -> delivered -> success
	headers := http.Header{HeaderSessionName: []string{"claude-2"}}
	cs := connect(t, rt, headers)

	res := callTool(t, cs, "clear", map[string]any{})
	if res.IsError {
		t.Fatalf("clear returned IsError, want success (subscriber present): %+v", res)
	}

	forwards := fn.ForwardsSnapshot()
	if len(forwards) != 1 {
		t.Fatalf("forwards = %d, want 1", len(forwards))
	}
	f := forwards[0]
	if f.Kind != contracts.NotificationKindClear {
		t.Errorf("kind = %q, want clear", f.Kind)
	}
	if f.EnvId != rt.Config.Env.EnvId {
		t.Errorf("envId = %q, want %q", f.EnvId, rt.Config.Env.EnvId)
	}
	if f.SessionName == nil || *f.SessionName != "claude-2" {
		t.Errorf("sessionName = %v, want %q", f.SessionName, "claude-2")
	}
	if f.Message != nil {
		t.Errorf("message = %v, want nil", f.Message)
	}
}

// TS-07-04 (WK-09): clear with the session header but ZERO subscribers returns an HONEST IsError
// ('...retry'); the clear forward is still attempted best-effort (one recorded, carrying the session).
func TestClearUndeliveredNoSubscriber(t *testing.T) {
	rt, fn := wiredRuntime(t)
	headers := http.Header{HeaderSessionName: []string{"claude-2"}}
	cs := connect(t, rt, headers) // no subscriber connected

	res := callTool(t, cs, "clear", map[string]any{})
	if !res.IsError {
		t.Fatalf("clear with no subscriber returned success, want IsError (undelivered)")
	}
	assertUndeliveredReadsHonestly(t, resultText(res))
	forwards := fn.ForwardsSnapshot()
	if len(forwards) != 1 {
		t.Fatalf("forwards = %d, want 1 (clear forward still attempted best-effort)", len(forwards))
	}
	if forwards[0].Kind != contracts.NotificationKindClear || forwards[0].SessionName == nil || *forwards[0].SessionName != "claude-2" {
		t.Errorf("forward = %+v, want a clear carrying session claude-2", forwards[0])
	}
}

// V01/V03: clear answers the full-buffer drop exactly as notification does — a lone subscriber that
// takes nothing is undelivered ("…retry"), and the clear forward is still attempted.
func TestClearUndeliveredFullSubscriberBuffer(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fillSubscriber(t, fn.Subscribe())
	headers := http.Header{HeaderSessionName: []string{"claude-2"}}
	cs := connect(t, rt, headers)

	res := callTool(t, cs, "clear", map[string]any{})
	if !res.IsError {
		t.Fatalf("clear into a full subscriber buffer returned success, want IsError (undelivered)")
	}
	assertUndeliveredReadsHonestly(t, resultText(res))
	if got := len(fn.ForwardsSnapshot()); got != 1 {
		t.Errorf("forwards = %d, want 1 (clear forward still attempted best-effort)", got)
	}
}

// V01: clear's mixed fan-out reports success — one full subscriber, one with room.
func TestClearDeliveredMixedFanOut(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fillSubscriber(t, fn.Subscribe())
	open := fn.Subscribe()
	headers := http.Header{HeaderSessionName: []string{"claude-2"}}
	cs := connect(t, rt, headers)

	res := callTool(t, cs, "clear", map[string]any{})
	if res.IsError {
		t.Fatalf("clear returned IsError, want success (one subscriber had room): %+v", res)
	}
	select {
	case got := <-open:
		if got.SessionName == nil || *got.SessionName != "claude-2" {
			t.Errorf("subscriber with room got %+v, want the clear carrying session claude-2", got)
		}
	default:
		t.Error("the subscriber with room received nothing")
	}
}

// TS-03-02: clear with no session header returns a tool error and forwards nothing.
func TestClearNoSessionHeaderErrors(t *testing.T) {
	rt, fn := wiredRuntime(t)
	cs := connect(t, rt, nil)

	res := callTool(t, cs, "clear", map[string]any{})
	if !res.IsError {
		t.Errorf("clear with no session header returned success, want a tool error")
	}
	if got := len(fn.ForwardsSnapshot()); got != 0 {
		t.Errorf("forwards = %d, want 0 with no resolvable session", got)
	}
}

// TS-03-03: an empty / whitespace session-header value (e.g. the unexpanded ${VAR:-} default
// resolving to empty) is treated as no-session — tool error, forwards nothing.
func TestClearEmptySessionHeaderErrors(t *testing.T) {
	cases := map[string]string{"empty": "", "whitespace": "   "}
	for name, val := range cases {
		t.Run(name, func(t *testing.T) {
			rt, fn := wiredRuntime(t)
			headers := http.Header{HeaderSessionName: []string{val}}
			cs := connect(t, rt, headers)

			res := callTool(t, cs, "clear", map[string]any{})
			if !res.IsError {
				t.Errorf("clear with %q session header returned success, want a tool error", val)
			}
			if got := len(fn.ForwardsSnapshot()); got != 0 {
				t.Errorf("forwards = %d, want 0 with an empty session", got)
			}
		})
	}
}

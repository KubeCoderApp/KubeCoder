package mcp

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sort"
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

// TS-02-01: notification forwards {kind:notification, envId, message} and returns success; the
// message body is carried verbatim and sessionName stays nil. A subscriber is connected so the
// delivery result is success (Task 5's new subscriber-dependent result) — this test's own
// dimension is the forward shape, not deliverability.
func TestNotificationForwards(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fn.Subscribe()
	cs := connect(t, rt, nil)

	res := callTool(t, cs, "notification", map[string]any{"message": "hi <b>there</b>"})
	if res.IsError {
		t.Fatalf("notification returned IsError, want success: %+v", res)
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

// TS-02-02 / TS-06-01 (WK-09): notification returns an honest tool error when no subscriber is
// connected — the forward could not have been delivered — but the forward is STILL attempted
// (best-effort delivery is unchanged; only the reported result differs).
func TestNotificationBestEffortNoSubscriber(t *testing.T) {
	rt, fn := wiredRuntime(t)
	cs := connect(t, rt, nil)

	res := callTool(t, cs, "notification", map[string]any{"message": "still ok"})
	if !res.IsError {
		t.Fatalf("notification returned success with no subscriber, want a tool error (WK-09)")
	}
	if got := len(fn.ForwardsSnapshot()); got != 1 {
		t.Errorf("forwards = %d, want 1 (forward attempted even with no subscriber)", got)
	}
}

// TS-02-03: notification does not require the session header — it succeeds without it. A
// subscriber is connected so this test keeps proving header optionality, not deliverability.
func TestNotificationDoesNotRequireSessionHeader(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fn.Subscribe()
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

// TS-03-01: clear forwards {kind:clear, envId, sessionName} read from the per-request header
// (under the shared HeaderSessionName constant); message stays nil. A subscriber is connected so
// this test keeps proving the forward shape, not deliverability.
func TestClearForwardsSessionFromHeader(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fn.Subscribe()
	headers := http.Header{HeaderSessionName: []string{"claude-2"}}
	cs := connect(t, rt, headers)

	res := callTool(t, cs, "clear", map[string]any{})
	if res.IsError {
		t.Fatalf("clear returned IsError, want success: %+v", res)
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

// TS-06-03 (WK-09): clear with a resolvable session but NO subscriber connected returns an honest
// tool error — the forward could not have been delivered — while the forward is STILL attempted
// (best-effort delivery unchanged, only the reported result differs). Symmetric with
// TestNotificationBestEffortNoSubscriber.
func TestClearNoSubscriberErrors(t *testing.T) {
	rt, fn := wiredRuntime(t)
	headers := http.Header{HeaderSessionName: []string{"claude-2"}}
	cs := connect(t, rt, headers)

	res := callTool(t, cs, "clear", map[string]any{})
	if !res.IsError {
		t.Fatalf("clear returned success with no subscriber, want a tool error (WK-09)")
	}
	if got := len(fn.ForwardsSnapshot()); got != 1 {
		t.Errorf("forwards = %d, want 1 (forward attempted even with no subscriber)", got)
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

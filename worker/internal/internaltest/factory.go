// Package internaltest provides shared test fixtures mirroring the Python conftest's
// make_settings / make_context: a Config factory and fake capability handlers. It is only
// imported from _test.go files.
package internaltest

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"sync"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// SeedSetupStatus publishes status into rt's advisory setup-status holder so server/writer
// tests can drive the /status + persisted-file setup block. Passing nil leaves the holder
// empty (Snapshot returns nil → omitempty drops the setup block).
func SeedSetupStatus(rt *runtime.Runtime, status *contracts.SetupStatus) {
	if status != nil {
		rt.SetupStatus.Replace(status)
	}
}

// SettingsOpts configures the Config factory (mirrors conftest._make_settings kwargs).
type SettingsOpts struct {
	ControlToken string
	HasToken     bool // when false, ControlToken is forced to "" (no token configured)
	Tunnel       bool
	TunnelName   string
	GithubLevel  contracts.GithubLevel
	Home         string
	WorkRoot     string
	VscodeData   string
	StatusFile   string
	AutoStart    bool
	Packages     []string // declared apt packages for the advisory setup sequence (slice 005)
	Setup        []string // manifest setup: commands for the advisory setup sequence (slice 005)
}

// MakeConfig builds a Config mirroring conftest._make_settings defaults.
func MakeConfig(opts SettingsOpts) *config.Config {
	if opts.Home == "" {
		opts.Home = "/tmp/kubecoder-test-home"
	}
	if opts.WorkRoot == "" {
		opts.WorkRoot = "/work"
	}
	if opts.GithubLevel == "" {
		opts.GithubLevel = contracts.GithubLevelRw
	}
	if opts.TunnelName == "" {
		opts.TunnelName = "ns-proj-abc123"
	}
	token := opts.ControlToken
	if !opts.HasToken {
		token = ""
	}

	env := contracts.WorkerEnvConfig{
		EnvId:       "ns-proj-abc123",
		Cwd:         "proj",
		Github:      contracts.WorkerGithub{Level: opts.GithubLevel},
		Preamble:    &contracts.WorkerPreamble{Facts: nil},
		Packages:    opts.Packages,
		Setup:       opts.Setup,
		ControlPort: 9000,
	}
	if opts.Tunnel {
		env.CodeTunnel = &contracts.WorkerCodeTunnel{AutoStart: opts.AutoStart, TunnelName: opts.TunnelName}
	}

	statusFile := opts.StatusFile
	if statusFile == "" {
		statusFile = opts.WorkRoot + "/.kubecoder/worker-status.json"
	}

	return &config.Config{
		Env:           env,
		ControlToken:  token,
		ControlPort:   9000,
		Home:          opts.Home,
		WorkRoot:      opts.WorkRoot,
		GhToken:       "gh-token",
		VscodeDataDir: opts.VscodeData,
		StatusFile:    statusFile,
	}
}

// FakeClaudeCode is a scripted ClaudeCode capability.
type FakeClaudeCode struct {
	Report contracts.ClaudeCodeStatus
}

func (f *FakeClaudeCode) Status() contracts.ClaudeCodeStatus { return f.Report }

// FakeCodeTunnel is a scripted CodeTunnel capability.
type FakeCodeTunnel struct {
	IsEnabled   bool
	Report      contracts.TunnelStatus
	StartReport contracts.TunnelStatus
	Stops       int
	RetainCalls int
	RetainErr   error
}

func (f *FakeCodeTunnel) Enabled() bool                  { return f.IsEnabled }
func (f *FakeCodeTunnel) Status() contracts.TunnelStatus { return f.Report }
func (f *FakeCodeTunnel) Start() contracts.TunnelStatus  { return f.StartReport }
func (f *FakeCodeTunnel) Stop()                          { f.Stops++ }
func (f *FakeCodeTunnel) RetainServer() error            { f.RetainCalls++; return f.RetainErr }

// FakeSessions is a scripted runtime.Sessions surface for server/status tests. List returns
// ListReport; ListLocal returns ListLocalReport (the summary-enriched localhost list); Get
// returns GetView unless GetErr is set; Start/Clear return OpResult unless their *Err is set;
// Stop records its calls.
type FakeSessions struct {
	ListReport      contracts.SessionListResponse
	ListLocalReport contracts.SessionListResponse
	GetView         contracts.SessionView
	GetErr          error
	OpResult        contracts.SessionOpResult
	StartErr        error
	ClearErr        error
	StopErr         error
	StopCalls       []string
	// StartCwds records the cwd each Start call received (server-side cwd-forwarding tests).
	StartCwds []string
}

func (f *FakeSessions) List() contracts.SessionListResponse      { return f.ListReport }
func (f *FakeSessions) ListLocal() contracts.SessionListResponse { return f.ListLocalReport }

func (f *FakeSessions) Get(name string) (contracts.SessionView, error) {
	if f.GetErr != nil {
		return contracts.SessionView{}, f.GetErr
	}
	return f.GetView, nil
}

func (f *FakeSessions) Start(cwd string) (contracts.SessionOpResult, error) {
	f.StartCwds = append(f.StartCwds, cwd)
	if f.StartErr != nil {
		return contracts.SessionOpResult{}, f.StartErr
	}
	return f.OpResult, nil
}

func (f *FakeSessions) Stop(name string) error {
	f.StopCalls = append(f.StopCalls, name)
	return f.StopErr
}

func (f *FakeSessions) Clear(name string) (contracts.SessionOpResult, error) {
	if f.ClearErr != nil {
		return contracts.SessionOpResult{}, f.ClearErr
	}
	return f.OpResult, nil
}

func (f *FakeSessions) RestoreAll() error              { return nil }
func (f *FakeSessions) FlipRunningToWasRunning() error { return nil }
func (f *FakeSessions) RunMonitor(context.Context)     {}

// FakeNotifier is a scripted runtime.Notifier for server/MCP/SSE tests. It records every
// forwarded value (Forwards) and maintains an in-memory subscriber registry like the real hub:
// Subscribe returns a buffered channel registered on the fake, Forward fans out to connected
// subscribers with a non-blocking send (best-effort drop on a full/absent subscriber), and
// Unsubscribe removes it. Tests inspect Forwards for the produced shapes and read a subscribed
// channel to assert delivery. Safe for concurrent use.
type FakeNotifier struct {
	mu          sync.Mutex
	Forwards    []contracts.AgentNotificationForward
	subscribers map[chan contracts.AgentNotificationForward]struct{}
}

// NewFakeNotifier builds an empty FakeNotifier.
func NewFakeNotifier() *FakeNotifier {
	return &FakeNotifier{subscribers: map[chan contracts.AgentNotificationForward]struct{}{}}
}

func (f *FakeNotifier) Forward(v contracts.AgentNotificationForward) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.Forwards = append(f.Forwards, v)
	for ch := range f.subscribers {
		select {
		case ch <- v:
		default:
		}
	}
}

func (f *FakeNotifier) Subscribe() chan contracts.AgentNotificationForward {
	ch := make(chan contracts.AgentNotificationForward, 8)
	f.mu.Lock()
	if f.subscribers == nil {
		f.subscribers = map[chan contracts.AgentNotificationForward]struct{}{}
	}
	f.subscribers[ch] = struct{}{}
	f.mu.Unlock()
	return ch
}

func (f *FakeNotifier) Unsubscribe(ch chan contracts.AgentNotificationForward) {
	f.mu.Lock()
	delete(f.subscribers, ch)
	f.mu.Unlock()
}

func (f *FakeNotifier) SubscriberCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.subscribers)
}

// ForwardsSnapshot returns a copy of the recorded forwards (safe to read concurrently).
func (f *FakeNotifier) ForwardsSnapshot() []contracts.AgentNotificationForward {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]contracts.AgentNotificationForward, len(f.Forwards))
	copy(out, f.Forwards)
	return out
}

// MakeRuntime builds a Runtime from opts with fake capabilities matching the tunnel flag.
func MakeRuntime(opts SettingsOpts) *runtime.Runtime {
	return MakeRuntimeWith(opts, &FakeSessions{})
}

// MakeRuntimeWith builds a Runtime from opts with the given Sessions fake (and the default
// fake claude-code + code-tunnel capabilities + a fresh FakeNotifier).
func MakeRuntimeWith(opts SettingsOpts, sessions runtime.Sessions) *runtime.Runtime {
	return MakeRuntimeWithNotifier(opts, sessions, NewFakeNotifier())
}

// MakeRuntimeWithNotifier builds a Runtime from opts with the given Sessions fake and the given
// Notifier (so MCP/SSE tests inject a recording FakeNotifier and inspect it).
func MakeRuntimeWithNotifier(opts SettingsOpts, sessions runtime.Sessions, notifier runtime.Notifier) *runtime.Runtime {
	cfg := MakeConfig(opts)
	claude := &FakeClaudeCode{Report: contracts.ClaudeCodeStatus{Enabled: true, SessionState: "stopped"}}
	tunnel := &FakeCodeTunnel{
		IsEnabled: opts.Tunnel,
		Report:    contracts.TunnelStatus{State: contracts.TunnelStateInactive},
	}
	return runtime.New(cfg, claude, tunnel, sessions, notifier)
}

// SeedRegistry writes a RuntimeState to runtime-state.json under workRoot (the worker-equivalent
// of staging a registry file for a test).
func SeedRegistry(t *testing.T, workRoot string, state contracts.RuntimeState) {
	t.Helper()
	if err := session.WriteRegistry(workRoot, state); err != nil {
		t.Fatalf("SeedRegistry: %v", err)
	}
}

// StageMarker writes a per-session-name marker under workRoot the way the SessionStart hook
// would (so a test can drive the marker fold / WK-09 resumedFrom derivation).
func StageMarker(t *testing.T, workRoot, name string, m session.Marker) {
	t.Helper()
	p := session.MarkerPath(workRoot, name)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	data, _ := json.Marshal(m)
	if err := os.WriteFile(p, data, 0o644); err != nil {
		t.Fatal(err)
	}
}

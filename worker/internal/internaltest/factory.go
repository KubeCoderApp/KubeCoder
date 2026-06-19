// Package internaltest provides shared test fixtures mirroring the Python conftest's
// make_settings / make_context: a Config factory and fake capability handlers. It is only
// imported from _test.go files.
package internaltest

import (
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
)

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
		Setup:       nil,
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
}

func (f *FakeCodeTunnel) Enabled() bool                  { return f.IsEnabled }
func (f *FakeCodeTunnel) Status() contracts.TunnelStatus { return f.Report }
func (f *FakeCodeTunnel) Start() contracts.TunnelStatus  { return f.StartReport }
func (f *FakeCodeTunnel) Stop()                          { f.Stops++ }

// MakeRuntime builds a Runtime from opts with fake capabilities matching the tunnel flag.
func MakeRuntime(opts SettingsOpts) *runtime.Runtime {
	cfg := MakeConfig(opts)
	claude := &FakeClaudeCode{Report: contracts.ClaudeCodeStatus{Enabled: true, SessionState: "stopped"}}
	tunnel := &FakeCodeTunnel{
		IsEnabled: opts.Tunnel,
		Report:    contracts.TunnelStatus{State: contracts.TunnelStateInactive},
	}
	return runtime.New(cfg, claude, tunnel)
}

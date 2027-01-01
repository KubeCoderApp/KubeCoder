package setup

import (
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
)

func stepNames(steps []namedStep) []string {
	out := make([]string, len(steps))
	for i, s := range steps {
		out[i] = s.name
	}
	return out
}

type namedStep struct {
	name    string
	enabled bool
}

func buildNamed(t *testing.T, opts internaltest.SettingsOpts) []namedStep {
	t.Helper()
	rt := internaltest.MakeRuntime(opts)
	steps := BuildSteps(rt, &recordingRunner{})
	out := make([]namedStep, len(steps))
	for i, s := range steps {
		out[i] = namedStep{name: s.Name, enabled: s.Enabled}
	}
	return out
}

func TestBuildStepsTunnelAutostart(t *testing.T) {
	steps := buildNamed(t, internaltest.SettingsOpts{Tunnel: true, AutoStart: true})
	want := []string{"github-auth", "render-claude-md", "launch-claude", "retain-vscode-server", "start-tunnel"}
	if got := stepNames(steps); !equal(got, want) {
		t.Fatalf("names = %v, want %v", got, want)
	}
	if !steps[3].enabled {
		t.Errorf("retain-vscode-server should always be enabled when the tunnel capability is present")
	}
	if !steps[4].enabled {
		t.Errorf("start-tunnel should be enabled when autoStart")
	}
}

func TestBuildStepsTunnelNoAutostart(t *testing.T) {
	steps := buildNamed(t, internaltest.SettingsOpts{Tunnel: true, AutoStart: false})
	want := []string{"github-auth", "render-claude-md", "launch-claude", "retain-vscode-server", "start-tunnel"}
	if got := stepNames(steps); !equal(got, want) {
		t.Fatalf("names = %v, want %v", got, want)
	}
	if !steps[3].enabled {
		t.Errorf("retain-vscode-server should be enabled even when autoStart is false (API start needs it in place)")
	}
	if steps[4].enabled {
		t.Errorf("start-tunnel should be present-but-disabled when autoStart false")
	}
}

func TestBuildStepsTunnelDisabled(t *testing.T) {
	steps := buildNamed(t, internaltest.SettingsOpts{Tunnel: false})
	want := []string{"github-auth", "render-claude-md", "launch-claude"}
	if got := stepNames(steps); !equal(got, want) {
		t.Fatalf("names = %v, want %v (no start-tunnel when disabled)", got, want)
	}
}

func equal(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

package main

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
)

// The bring-up establish runs in an env with NO code-tunnel capability: cfg.TunnelEnabled() is false
// and the shared Machine settings link is established anyway. setup.LinkSharedMachineSettings reads
// no capability at all, so this seam is where a tunnel gate would have to be written — and where the
// "every env pod" rule is pinned. Gating or dropping establishMachineSettings' own call to it turns
// this red.
func TestEstablishMachineSettingsLinksWithoutACodeTunnel(t *testing.T) {
	home := filepath.Join(t.TempDir(), "home")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home, Tunnel: false})
	if cfg.TunnelEnabled() {
		t.Fatal("the no-tunnel fixture must have no code-tunnel capability")
	}

	establishMachineSettings(cfg)

	dest, err := os.Readlink(cfg.MachineSettingsLink())
	if err != nil {
		t.Fatalf("Machine settings should be a symlink after bring-up in a no-tunnel env: %v", err)
	}
	if dest != cfg.MachineSettingsShared() {
		t.Errorf("settings.json -> %q, want the shared file %q", dest, cfg.MachineSettingsShared())
	}
}

// A failed establish is NON-fatal: it logs and returns rather than propagating (it has no return
// value). A regular file where the shared dir belongs makes the underlying MkdirAll fail, and the
// absent link proves the failing path was the one taken.
func TestEstablishMachineSettingsFailureIsNonFatal(t *testing.T) {
	home := filepath.Join(t.TempDir(), "home")
	if err := os.MkdirAll(home, 0o755); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := os.WriteFile(filepath.Dir(cfg.MachineSettingsShared()), []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}

	establishMachineSettings(cfg)

	if _, err := os.Lstat(cfg.MachineSettingsLink()); !os.IsNotExist(err) {
		t.Errorf("link present after a failed establish (stat err = %v)", err)
	}
}

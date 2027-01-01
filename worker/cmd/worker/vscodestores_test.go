package main

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
)

// A failed prune is NON-fatal: it logs and returns rather than propagating (it has no return value).
// A regular file where ~/.vscode-server belongs fails the Remote-SSH store's listing, and the emptied
// tunnel store proves the prune ran on past it.
func TestPruneVscodeStoresFailureIsNonFatal(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := os.WriteFile(cfg.VscodeRemoteDir(), []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	store := filepath.Join(home, config.VscodeServerDirname)
	if err := os.MkdirAll(filepath.Join(store, "Stable-abc123"), 0o755); err != nil {
		t.Fatal(err)
	}

	pruneVscodeStores(cfg)

	entries, err := os.ReadDir(store)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Errorf("tunnel store holds %d entries after the prune, want it emptied", len(entries))
	}
}

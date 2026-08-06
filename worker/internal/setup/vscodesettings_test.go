package setup

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

func readText(t *testing.T, path string) string {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read %s: %v", path, err)
	}
	return string(raw)
}

// The link is established in EVERY env pod — with a code-tunnel capability and without one alike —
// creating the whole ~/.vscode-server/data/Machine chain and seeding the shared file with "{}".
func TestLinkSharedMachineSettingsEstablishesLinkInEveryEnv(t *testing.T) {
	for _, tc := range []struct {
		name   string
		tunnel bool
	}{
		{name: "no code-tunnel capability", tunnel: false},
		{name: "code-tunnel capability", tunnel: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			home := filepath.Join(t.TempDir(), "home")
			cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home, Tunnel: tc.tunnel})

			if err := LinkSharedMachineSettings(cfg); err != nil {
				t.Fatalf("LinkSharedMachineSettings: %v", err)
			}

			link := filepath.Join(home, ".vscode-server", "data", "Machine", "settings.json")
			shared := filepath.Join(home, ".vscode-server-shared", "Machine-settings.json")
			if link != cfg.MachineSettingsLink() || shared != cfg.MachineSettingsShared() {
				t.Fatalf("paths = %q / %q, want %q / %q", cfg.MachineSettingsLink(), cfg.MachineSettingsShared(), link, shared)
			}
			dest, err := os.Readlink(link)
			if err != nil {
				t.Fatalf("Machine settings should be a symlink: %v", err)
			}
			if dest != shared {
				t.Errorf("settings.json -> %q, want the shared file %q", dest, shared)
			}
			if !filepath.IsAbs(dest) {
				t.Errorf("link target %q is not absolute", dest)
			}
			if got := readText(t, shared); got != "{}" {
				t.Errorf("seeded shared file = %q, want {}", got)
			}
			if got := readText(t, link); got != "{}" {
				t.Errorf("settings read through the link = %q, want {}", got)
			}
		})
	}
}

// Seed-only-when-absent: an existing shared file holds settings the operator saved and is never read,
// rewritten or truncated.
func TestLinkSharedMachineSettingsNeverTouchesExistingSharedFile(t *testing.T) {
	home := filepath.Join(t.TempDir(), "home")
	shared := filepath.Join(home, ".vscode-server-shared", "Machine-settings.json")
	if err := os.MkdirAll(filepath.Dir(shared), 0o755); err != nil {
		t.Fatal(err)
	}
	saved := `{"editor.fontSize": 14}`
	if err := os.WriteFile(shared, []byte(saved), 0o644); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})

	if err := LinkSharedMachineSettings(cfg); err != nil {
		t.Fatalf("LinkSharedMachineSettings: %v", err)
	}

	if got := readText(t, shared); got != saved {
		t.Errorf("shared file = %q, want the saved settings %q untouched", got, saved)
	}
	if got := readText(t, cfg.MachineSettingsLink()); got != saved {
		t.Errorf("settings read through the link = %q, want the saved settings %q", got, saved)
	}
}

// The occupant at the link path is deleted regardless of its contents, a stale link is retargeted,
// and a correct link is an idempotent no-op that leaves the shared settings alone.
func TestLinkSharedMachineSettingsOccupantRemoval(t *testing.T) {
	t.Run("regular file occupant is replaced", func(t *testing.T) {
		home := filepath.Join(t.TempDir(), "home")
		cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
		link := cfg.MachineSettingsLink()
		if err := os.MkdirAll(filepath.Dir(link), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(link, []byte(`{"per.pod": true}`), 0o644); err != nil {
			t.Fatal(err)
		}

		if err := LinkSharedMachineSettings(cfg); err != nil {
			t.Fatalf("LinkSharedMachineSettings: %v", err)
		}

		dest, err := os.Readlink(link)
		if err != nil {
			t.Fatalf("settings.json should now be a symlink: %v", err)
		}
		if dest != cfg.MachineSettingsShared() {
			t.Errorf("settings.json -> %q, want %q", dest, cfg.MachineSettingsShared())
		}
		// The per-pod occupant's contents are dropped, not promoted into the shared file.
		if got := readText(t, cfg.MachineSettingsShared()); got != "{}" {
			t.Errorf("shared file = %q, want the {} seed", got)
		}
	})

	t.Run("stale link occupant is retargeted", func(t *testing.T) {
		root := t.TempDir()
		home := filepath.Join(root, "home")
		cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
		link := cfg.MachineSettingsLink()
		if err := os.MkdirAll(filepath.Dir(link), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(filepath.Join(root, "elsewhere", "settings.json"), link); err != nil {
			t.Fatal(err)
		}

		if err := LinkSharedMachineSettings(cfg); err != nil {
			t.Fatalf("LinkSharedMachineSettings: %v", err)
		}

		dest, err := os.Readlink(link)
		if err != nil {
			t.Fatalf("settings.json should be a symlink: %v", err)
		}
		if dest != cfg.MachineSettingsShared() {
			t.Errorf("stale link -> %q, want it retargeted to %q", dest, cfg.MachineSettingsShared())
		}
	})

	t.Run("correct link is a no-op", func(t *testing.T) {
		home := filepath.Join(t.TempDir(), "home")
		cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
		if err := LinkSharedMachineSettings(cfg); err != nil {
			t.Fatalf("first LinkSharedMachineSettings: %v", err)
		}
		saved := `{"window.zoomLevel": 1}`
		if err := os.WriteFile(cfg.MachineSettingsShared(), []byte(saved), 0o644); err != nil {
			t.Fatal(err)
		}

		if err := LinkSharedMachineSettings(cfg); err != nil {
			t.Fatalf("second LinkSharedMachineSettings (already linked): %v", err)
		}

		dest, err := os.Readlink(cfg.MachineSettingsLink())
		if err != nil || dest != cfg.MachineSettingsShared() {
			t.Fatalf("idempotent re-run changed the link: dest=%q err=%v", dest, err)
		}
		if got := readText(t, cfg.MachineSettingsShared()); got != saved {
			t.Errorf("shared settings disturbed by the idempotent re-run = %q, want %q", got, saved)
		}
	})
}

// A pod start finds the settings another env saved: the per-env ~/.vscode-server overlay comes up
// without the link, and re-establishing it resolves to the shared file's current contents.
func TestLinkSharedMachineSettingsSurvivesAFreshOverlay(t *testing.T) {
	home := filepath.Join(t.TempDir(), "home")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := LinkSharedMachineSettings(cfg); err != nil {
		t.Fatalf("first LinkSharedMachineSettings: %v", err)
	}
	saved := `{"terminal.integrated.fontSize": 12}`
	if err := os.WriteFile(cfg.MachineSettingsShared(), []byte(saved), 0o644); err != nil {
		t.Fatal(err)
	}

	// Next pod start: the per-env overlay is empty again.
	if err := os.RemoveAll(filepath.Join(home, ".vscode-server")); err != nil {
		t.Fatal(err)
	}
	if err := LinkSharedMachineSettings(cfg); err != nil {
		t.Fatalf("LinkSharedMachineSettings after restart: %v", err)
	}

	if got := readText(t, cfg.MachineSettingsLink()); got != saved {
		t.Errorf("settings read through the re-established link = %q, want %q", got, saved)
	}
}

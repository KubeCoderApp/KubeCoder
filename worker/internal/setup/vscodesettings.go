package setup

import (
	"log/slog"
	"os"
	"path/filepath"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
)

// machineSettingsSeed is what a not-yet-existing shared settings file is created with: an empty JSON
// object, the document VS Code writes its first Machine setting into.
const machineSettingsSeed = "{}"

// LinkSharedMachineSettings makes the VS Code Remote server's per-pod Machine settings file
// (~/.vscode-server/data/Machine/settings.json) an ABSOLUTE symlink onto the one fleet-shared file in
// the shared ZFS home (~/.vscode-server-shared/Machine-settings.json), so a Machine-level setting
// saved through a remote session in any env is the setting every env opens with. It mirrors the
// tunnel's linkSharedAuth: a Readlink==target idempotent no-op, an Lstat+RemoveAll of any other
// occupant (the Remote server's own settings.json or a stale link) regardless of its contents, then
// Symlink; the shared target is never removed. The shared file is seeded ONLY when absent — an
// existing one holds saved settings and is never read, rewritten or truncated.
//
// ~/.vscode-server is a per-env persistent overlay, so the link is per-pod state that has to be
// re-established at every start; the shared target is not. It runs in EVERY env pod: the Remote
// server's data dir is unrelated to the code-tunnel capability, so the link depends neither on a
// tunnel being configured nor on one having been started.
func LinkSharedMachineSettings(cfg *config.Config) error {
	shared, link := cfg.MachineSettingsShared(), cfg.MachineSettingsLink()

	if err := os.MkdirAll(filepath.Dir(shared), 0o755); err != nil {
		return err
	}
	if _, err := os.Stat(shared); os.IsNotExist(err) {
		if err := os.WriteFile(shared, []byte(machineSettingsSeed), 0o644); err != nil {
			return err
		}
	}
	if err := os.MkdirAll(filepath.Dir(link), 0o755); err != nil {
		return err
	}

	if dest, err := os.Readlink(link); err == nil && dest == shared {
		return nil
	}
	if _, err := os.Lstat(link); err == nil {
		if err := os.RemoveAll(link); err != nil {
			return err
		}
	}
	if err := os.Symlink(shared, link); err != nil {
		return err
	}
	slog.Info("linked VS Code Machine settings to the shared file", "target", shared)
	return nil
}

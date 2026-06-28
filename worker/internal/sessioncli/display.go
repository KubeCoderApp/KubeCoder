package sessioncli

import "github.com/pvginkel/KubeCoder/worker/internal/workpath"

// displayCwd renders a recorded absolute cwd in the operator-facing relative-under-/work form
// (D087), delegating to the shared workpath.Display rule so the picker and the launch-cwd discovery
// routine render identically. It is DISPLAY-ONLY (renderEntry + the no-TTY hint) — the stored cwd,
// the pwd filter match, and the launch cd target keep the canonical absolute form, so this never
// feeds back into matching or launching.
func displayCwd(cwd string) string {
	return workpath.Display(cwd)
}

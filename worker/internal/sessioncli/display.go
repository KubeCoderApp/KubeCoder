package sessioncli

import "github.com/KubeCoderApp/KubeCoder/worker/internal/workpath"

// displayCwd renders a recorded absolute cwd in the operator-facing relative-under-/work form
// (D087), delegating to the shared workpath.Display rule so the picker and the launch-cwd discovery
// routine render identically. Its own output is print-only — the Reconnect tab's row meta, the
// `kc session list` directory column, renderStatus's `Directory:` line — while the stored cwd and
// the pwd filter match (which compares recorded cwds against the absolute pwd) keep the canonical
// absolute form.
//
// The shared rule is not print-only everywhere, though: buildFolderEntries matches the New tab's
// candidates against the rendered target in display space, and a candidate row's launchCwd IS its
// rendered string — sent verbatim to Client.Start and re-rooted onto /work by
// config.ResolveLaunchCwd. A change to workpath.Display moves both.
func displayCwd(cwd string) string {
	return workpath.Display(cwd)
}

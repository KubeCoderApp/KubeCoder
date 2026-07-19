package sessioncli

import (
	"fmt"

	"github.com/pvginkel/KubeCoder/worker/internal/workpath"
)

// folderEntry is one selectable folder row on the picker's New tab (slice 050, D104):
//   - display is the label rendered in the tab — a discovered candidate's own /work-relative string
//     verbatim, or the target row's "Current folder (…)" / "Requested folder (…)" form;
//   - launchCwd is the value sent VERBATIM to Client.Start — a candidate's /work-relative string
//     (which round-trips through ResolveLaunchCwd, re-rooted onto /work), or the ABSOLUTE target path
//     for the target row (so the recorded cwd matches future pwd filters, D082);
//   - isTarget marks the TARGET row: the one entry that is not a discovered candidate. Whether it is
//     pre-selected depends on where the target came from, not on the fact that it is this row — see
//     buildFolderEntries.
type folderEntry struct {
	display   string
	launchCwd string
	isTarget  bool
}

// The target row's two label forms. The row is ONE concept — the target folder, offered because it is
// not among the discovered candidates — and the label says which kind of target it is, so a row
// created by `--cwd /home/me/scratch` never claims to be the folder the operator is standing in.
// Both render the target through workpath.Display (D087): /work-relative under /work, absolute
// verbatim outside it.
const (
	currentFolderLabel   = "Current folder (%s)"
	requestedFolderLabel = "Requested folder (%s)"
)

// buildFolderEntries turns the discovered candidates (in discovery order, primary repo first) into
// the New tab's rows and returns the initial cursor.
//
// `target` is the folder this invocation is aimed at — the resolved `--cwd` when the flag named one,
// else the caller's pwd — and `requested` says which of those two it was. Both of the target's roles
// read that one value:
//
//   - the target MATCHES a candidate (compared in display space, workpath.Display, exactly as before)
//     -> pre-highlight that candidate and append NO target row. A single Enter launches there.
//   - the target matches NOTHING -> append it as the target row, launching the target path verbatim.
//     It is PRE-SELECTED when the target came from `--cwd` (the operator named that folder) and left
//     unselected with the cursor on the first candidate when it is merely the pwd (they asked for a
//     session, not for this folder) — the pre-rework behaviour of the current-folder row.
//
// Pre-selection therefore keys on where the target came FROM, never on whether it matched. That is
// what keeps `--cwd` live under `--ui` even when it resolves outside /work: workpath.Display returns
// such a path verbatim, so no /work-relative candidate can match it and the target row is the only
// way the flag can reach the tab at all.
//
// It is reached with ANY candidate count, the empty list included: the New tab is built on every path
// that opens the picker, and a failed or empty candidate fetch must not cost the operator that tab
// (PD-2). With no candidates the result is exactly the target row at cursor 0, which is why the tab
// is never empty.
func buildFolderEntries(cands []string, target string, requested bool) ([]folderEntry, int) {
	displayTarget := workpath.Display(target)

	entries := make([]folderEntry, 0, len(cands)+1)
	matchIdx := -1
	for i, c := range cands {
		entries = append(entries, folderEntry{display: c, launchCwd: c})
		if c == displayTarget {
			matchIdx = i
		}
	}
	if matchIdx >= 0 {
		return entries, matchIdx
	}

	label, cursor := currentFolderLabel, 0
	if requested {
		label, cursor = requestedFolderLabel, len(entries)
	}
	entries = append(entries, folderEntry{
		display:   fmt.Sprintf(label, displayTarget),
		launchCwd: target,
		isTarget:  true,
	})
	return entries, cursor
}

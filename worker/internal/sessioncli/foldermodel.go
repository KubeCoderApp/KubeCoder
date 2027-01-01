package sessioncli

import (
	"fmt"
	"slices"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/workpath"
)

// folderEntry is one selectable folder row on the picker's New tab (slice 050, D104):
//   - display is the label rendered in the tab — a discovered candidate's own /work-relative string
//     verbatim, or the target row's "Current folder (…)" / "Requested folder (…)" form;
//   - launchCwd is the value sent VERBATIM to Client.Start — a candidate's /work-relative string
//     (which round-trips through ResolveLaunchCwd, re-rooted onto /work), or the ABSOLUTE target path
//     for the target row (so the recorded cwd matches future pwd filters, D082);
//   - isTarget marks the TARGET row: the one entry that is not a discovered candidate. It says what
//     the row IS, not whether it is highlighted — the pre-selection is a separate question, answered
//     by what the target resolves to (see buildFolderEntries).
type folderEntry struct {
	display   string
	launchCwd string
	isTarget  bool
}

// The target row's two label forms. The row is ONE concept — the target folder, offered because it is
// not among the discovered candidates — and the label says which kind of target it is, so a row
// aimed at /home/me/scratch never claims to be the folder the operator is standing in, and a row that
// IS the folder they are standing in never claims to be somewhere they asked for.
// Both render the target through workpath.Display (D087): /work-relative under /work, absolute
// verbatim outside it.
const (
	currentFolderLabel   = "Current folder (%s)"
	requestedFolderLabel = "Requested folder (%s)"
)

// withConfiguredCwd is the New tab's folder list: the discovered candidates in discovery order,
// preceded by the env's configured launch folder when discovery did not already list it. Discovery
// offers only folders carrying a tracked CLAUDE.md, so the folder a cwd-less start launches in — the
// primary repo — can be missing from it; it is always offered all the same, as an ordinary row
// (vscode-desktop's launchFolderPicks applies the same rule). Both strings come from one response in
// one /work-relative display form (D087), so membership is a plain string match. An empty configured
// folder — a failed fetch — adds nothing.
func withConfiguredCwd(cands []string, configured string) []string {
	if configured == "" || slices.Contains(cands, configured) {
		return cands
	}
	return append([]string{configured}, cands...)
}

// buildFolderEntries turns the offered folders (withConfiguredCwd's list, primary repo first) into the
// New tab's rows and returns the initial cursor.
//
// `target` is the folder this invocation is aimed at — the resolved `--cwd` when the flag named one,
// else the caller's pwd — and `pwd` is the folder the operator is actually standing in. The target's
// two roles both read it:
//
//   - the target MATCHES a candidate (compared in display space, workpath.Display, exactly as before)
//     -> pre-highlight that candidate and append NO target row. A single Enter launches there.
//   - the target matches NOTHING -> append it as the target row, launching the target path verbatim.
//
// Whether that row is PRE-SELECTED keys on what the target RESOLVES TO, never on where it came from:
// a target equal to `pwd` is the folder the operator is already standing in, so it stays unselected
// with the cursor on the first candidate (they asked for a session, not for this folder — the
// pre-rework behaviour of the current-folder row), while any other target is pre-selected, because
// they named a folder they are not standing in. The label reads off the SAME test, so the two can
// never disagree — the row cannot be pre-selected while claiming to be the current folder, nor sit
// unselected while claiming to be a requested one.
//
// Keying on resolution rather than on "came from --cwd" is what keeps `kc session --ui --cwd .`
// self-consistent: that flag names the folder the operator is standing in, so it must behave exactly
// as no flag at all rather than moving the highlight onto a row labelled `Requested folder`.
//
// It also keeps `--cwd` live when it resolves outside /work: workpath.Display returns such a path
// verbatim, so no /work-relative candidate can match it, and the target row is the only way the flag
// can reach the tab at all.
//
// It is reached with ANY candidate count, the empty list included: the New tab is built on every path
// that opens the picker, and a failed or empty candidate fetch must not cost the operator that tab
// (PD-2). With no candidates the result is exactly the target row at cursor 0.
//
// omitCurrent is `--omit-current-folder` (R2), and it drops EXACTLY the row it is named after: the
// appended row in its `Current folder (…)` form. A target that matched a candidate has no appended row
// to drop, and a `Requested folder (…)` row — a folder the operator is NOT standing in — is a
// different row and survives. It is honoured unconditionally, so it is also the one input that can
// leave the tab with no rows at all (a failed candidate fetch, which loses the configured launch folder
// too), which the tab renders as an empty state.
func buildFolderEntries(cands []string, target, pwd string, omitCurrent bool) ([]folderEntry, int) {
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

	label, cursor := requestedFolderLabel, len(entries)
	if target == pwd {
		if omitCurrent {
			return entries, 0
		}
		label, cursor = currentFolderLabel, 0
	}
	entries = append(entries, folderEntry{
		display:   fmt.Sprintf(label, displayTarget),
		launchCwd: target,
		isTarget:  true,
	})
	return entries, cursor
}

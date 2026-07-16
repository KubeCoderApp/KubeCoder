package sessioncli

import (
	"fmt"

	"github.com/pvginkel/KubeCoder/worker/internal/workpath"
)

// folderEntry is one selectable folder row in the launch-folder view (slice 050, D104):
//   - display is the /work-relative label rendered in the view (a candidate string verbatim, or
//     "Current folder (<display-pwd>)" for the synthetic current-folder row);
//   - launchCwd is the value sent VERBATIM to Client.Start — a discovered candidate's own
//     /work-relative string (round-trips through ResolveLaunchCwd, re-rooted onto /work), or the
//     ABSOLUTE pwd for the current-folder row (so the recorded cwd matches future pwd filters, D082);
//   - isCurrent marks the synthetic current-folder row (the one the build helper never pre-highlights).
type folderEntry struct {
	display   string
	launchCwd string
	isCurrent bool
}

// buildFolderEntries turns the discovered candidates (in discovery order, primary repo first) into
// the view's rows and returns the initial cursor (the pre-highlight index, WK-02/03/04):
//   - each candidate becomes a row whose launchCwd IS the candidate string (display-space label);
//   - if workpath.Display(pwd) equals a candidate (the calling cwd is a candidate), pre-highlight
//     that row — a single Enter launches in the current folder (WK-03) — and append NO synthetic row;
//   - otherwise append an unhighlighted "Current folder (<display-pwd>)" row launching the ABSOLUTE
//     pwd (WK-04, Q5), with the cursor starting on the FIRST candidate (index 0), never this row.
//
// It is only reached with >=1 candidate (the create funnel short-circuits an empty list to a pwd
// create before the view is built), so cursor 0 is always a real candidate.
func buildFolderEntries(cands []string, pwd string) ([]folderEntry, int) {
	displayPwd := workpath.Display(pwd)

	entries := make([]folderEntry, 0, len(cands)+1)
	matchIdx := -1
	for i, c := range cands {
		entries = append(entries, folderEntry{display: c, launchCwd: c, isCurrent: false})
		if c == displayPwd {
			matchIdx = i
		}
	}
	if matchIdx >= 0 {
		return entries, matchIdx
	}

	// The calling cwd is not a candidate: offer it as an unhighlighted current-folder row launching
	// the absolute pwd, with the cursor on the first discovered candidate.
	entries = append(entries, folderEntry{
		display:   fmt.Sprintf("Current folder (%s)", displayPwd),
		launchCwd: pwd,
		isCurrent: true,
	})
	return entries, 0
}

// folderView is the launch-folder view of the program (D104) — a single-line analogue of the session
// view reusing the same styleSet/chevron render, with no Ctrl+A toggle and no two-line session
// metadata (folders are flat). Like sessionView it is a VIEW, not a tea.Model: sessionApp (app.go)
// owns the keymap, the viewport height and the frame.
type folderView struct {
	entries []folderEntry
	cursor  int
	// loading marks the candidate fetch as in flight: the frame between the "Start new session"
	// keypress and the candidates landing. The fetch is a localhost round-trip, so that gap is a
	// real frame the operator sees, not an instant. A view the program STARTS on is never loading —
	// its candidates are fetched before the program (newFolderApp).
	loading bool
}

// folderLoadingLabel is the single row the folder view shows while the candidate fetch is in flight.
const folderLoadingLabel = "Loading folders…"

// folderFooter is the folder view's one-line cancel hint (Q3 — the list is exactly the candidates
// plus the optional current-folder row, so there is no synthetic Exit row to lean on). It is the
// frame's closing line, with no blank line above it.
const folderFooter = "esc · cancel"

// renderEntry renders folder row i as its display LINES: one bold title, carrying the accent chevron
// on the selected row and a chevron-width indent otherwise so titles align (folderRowsPer, app.go).
func (v folderView) renderEntry(i int, styles styleSet) []string {
	e := v.entries[i]
	if i == v.cursor {
		return []string{styles.selectedTitle.Render(chevron + e.display)}
	}
	return []string{chevronBlank + styles.unselectedTitle.Render(e.display)}
}

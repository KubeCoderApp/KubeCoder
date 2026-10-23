package sessioncli

import (
	"slices"
	"testing"
)

// --- withConfiguredCwd: the configured launch folder joins the candidates exactly once ---

// Discovery missed the configured folder (it carries no tracked CLAUDE.md): it is prepended, the
// candidates keep their order behind it, and the caller's slice is left as it was.
func TestWithConfiguredCwdPrependsAMissingFolder(t *testing.T) {
	cands := []string{"KubeCoder/worker", "Other"}
	got := withConfiguredCwd(cands, "KubeCoder")
	if want := []string{"KubeCoder", "KubeCoder/worker", "Other"}; !slices.Equal(got, want) {
		t.Errorf("folders = %v, want %v", got, want)
	}
	if want := []string{"KubeCoder/worker", "Other"}; !slices.Equal(cands, want) {
		t.Errorf("candidates = %v after the call, want them untouched", cands)
	}
}

// A configured folder discovery already lists stays where discovery put it and is not added again;
// an empty one (a failed fetch) adds nothing.
func TestWithConfiguredCwdNeverDuplicates(t *testing.T) {
	cands := []string{"Other", "KubeCoder"}
	if got := withConfiguredCwd(cands, "KubeCoder"); !slices.Equal(got, cands) {
		t.Errorf("folders = %v, want the candidates unchanged %v", got, cands)
	}
	if got := withConfiguredCwd(nil, ""); len(got) != 0 {
		t.Errorf("folders = %v, want none for an empty configured folder", got)
	}
}

// The configured folder that is ALSO the folder the operator stands in is one row: it is
// pre-highlighted as a matched candidate, so no `Current folder (…)` row repeats it — with or without
// --omit-current-folder.
func TestWithConfiguredCwdAsTheCurrentFolderIsOneRow(t *testing.T) {
	for _, omit := range []bool{false, true} {
		entries, cursor := buildFolderEntries(withConfiguredCwd([]string{"Other"}, "KubeCoder"), "/work/KubeCoder", "/work/KubeCoder", omit)
		if got := len(entries); got != 2 || cursor != 0 || entries[0].display != "KubeCoder" || entries[0].isTarget {
			t.Errorf("omit=%v: entries = %+v at cursor %d, want KubeCoder pre-highlighted then Other, no target row", omit, entries, cursor)
		}
	}
}

// --- buildFolderEntries: the New tab's rows and its pre-selection rule (CT-09) ---
//
// The builder takes the TARGET folder and the caller's PWD. Pre-selection and the target row's label
// both read one test — does the target resolve to the pwd — so they cannot disagree, and neither
// keys on whether `--cwd` was the thing that named the target.

// WK-02: candidates render in discovery order with launchCwd == the candidate string and no target
// marker; when the target matches none of them, the target row is appended.
func TestBuildFolderEntriesOrderAndTargetRow(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder", "DesignAssistant"}
	entries, cursor := buildFolderEntries(cands, "/work/Other", "/work/Other", false)
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0 (the first candidate, not the target row)", cursor)
	}
	for i, c := range cands {
		if entries[i].display != c || entries[i].launchCwd != c || entries[i].isTarget {
			t.Errorf("entries[%d] = %+v, want display/launchCwd %q and no target marker", i, entries[i], c)
		}
	}
	last := entries[len(entries)-1]
	if !last.isTarget || last.launchCwd != "/work/Other" {
		t.Errorf("last entry = %+v, want the target row launching the ABSOLUTE target", last)
	}
}

// WK-03: when workpath.Display(target) matches a candidate, that candidate is pre-highlighted and NO
// target row is appended — the unchanged behaviour when the target is the caller's pwd.
func TestBuildFolderEntriesPreHighlightMatch(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder", "DesignAssistant"}
	entries, cursor := buildFolderEntries(cands, "/work/KubeCoder/worker", "/work/KubeCoder/worker", false)
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0 (the matching candidate KubeCoder/worker)", cursor)
	}
	if len(entries) != len(cands) {
		t.Fatalf("entries len = %d, want %d (no target row when the target is a candidate)", len(entries), len(cands))
	}
	for _, e := range entries {
		if e.isTarget {
			t.Errorf("entry %+v is marked as the target row; want none on a match", e)
		}
	}

	// A match on a non-first candidate pre-highlights its index.
	if _, cursor2 := buildFolderEntries(cands, "/work/KubeCoder", "/work/KubeCoder", false); cursor2 != 1 {
		t.Errorf("cursor = %d, want 1 (KubeCoder is the second candidate)", cursor2)
	}
}

// A `--cwd` target that IS a candidate pre-highlights that candidate exactly like a pwd target: the
// target row exists only when nothing matched, so aiming elsewhere cannot conjure one.
func TestBuildFolderEntriesTargetAwayFromPwdMatchingACandidate(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder"}
	entries, cursor := buildFolderEntries(cands, "/work/KubeCoder", "/work/Elsewhere", false)
	if cursor != 1 || len(entries) != 2 {
		t.Fatalf("entries = %+v at cursor %d, want the 2 candidates with KubeCoder pre-highlighted", entries, cursor)
	}
}

// WK-04: a non-candidate target that IS the pwd appends an UNSELECTED `Current folder (<rel>)` row
// whose label is /work-relative but whose launchCwd is the ABSOLUTE path; the cursor stays on
// candidate 0.
func TestBuildFolderEntriesPwdTargetInWork(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/work/Other", "/work/Other", false)
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0 (the first candidate, not the target row)", cursor)
	}
	last := entries[len(entries)-1]
	if !last.isTarget {
		t.Fatalf("last entry = %+v, want the target row", last)
	}
	if last.display != "Current folder (Other)" {
		t.Errorf("label = %q, want %q (/work-relative, D087)", last.display, "Current folder (Other)")
	}
	if last.launchCwd != "/work/Other" {
		t.Errorf("launchCwd = %q, want the ABSOLUTE /work/Other", last.launchCwd)
	}
}

// WK-04: a pwd target OUTSIDE /work renders verbatim in the label and launches the absolute path.
func TestBuildFolderEntriesPwdTargetOutsideWork(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/home/me", "/home/me", false)
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0", cursor)
	}
	last := entries[len(entries)-1]
	if last.display != "Current folder (/home/me)" || last.launchCwd != "/home/me" {
		t.Errorf("target row = %+v, want the absolute-verbatim current-folder form", last)
	}
}

// CT-09: a target that matches nothing AND is not the pwd becomes a PRE-SELECTED row labelled
// `Requested folder (…)`. Both halves matter: the pre-selection is what makes an explicit target do
// something, and the label is what keeps the one row the design pre-selects from claiming to be a
// folder the operator is not standing in. This is also what keeps `--cwd` live outside /work, where
// workpath.Display returns the path verbatim so no /work-relative candidate can ever match it.
func TestBuildFolderEntriesTargetAwayFromPwdIsPreSelectedAndLabelled(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder"}
	entries, cursor := buildFolderEntries(cands, "/home/me/scratch", "/work/Elsewhere", false)
	if len(entries) != 3 {
		t.Fatalf("entries = %+v, want the 2 candidates plus the target row", entries)
	}
	if cursor != 2 {
		t.Errorf("cursor = %d, want 2 (the target is a folder the operator is not standing in)", cursor)
	}
	row := entries[2]
	if !row.isTarget {
		t.Errorf("row %+v is not marked as the target row", row)
	}
	if row.display != "Requested folder (/home/me/scratch)" {
		t.Errorf("label = %q, want %q — never the current-folder wording", row.display, "Requested folder (/home/me/scratch)")
	}
	if row.launchCwd != "/home/me/scratch" {
		t.Errorf("launchCwd = %q, want the target verbatim", row.launchCwd)
	}
}

// A target away from the pwd but INSIDE /work keeps the /work-relative render in its label while
// still launching the absolute path.
func TestBuildFolderEntriesTargetAwayFromPwdInWork(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/work/Scratch", "/work/Elsewhere", false)
	if cursor != 1 {
		t.Fatalf("cursor = %d, want 1 (the pre-selected target row)", cursor)
	}
	if entries[1].display != "Requested folder (Scratch)" {
		t.Errorf("label = %q, want %q", entries[1].display, "Requested folder (Scratch)")
	}
	if entries[1].launchCwd != "/work/Scratch" {
		t.Errorf("launchCwd = %q, want the ABSOLUTE /work/Scratch", entries[1].launchCwd)
	}
}

// CT-09's discriminating case, and the reason the rule keys on RESOLUTION rather than on "came from
// --cwd": `kc session --ui --cwd .` names the folder the operator is already standing in. A
// provenance rule would move the highlight onto a row labelled `Requested folder` for the current
// folder — the mirror image of the mislabel CT-09 exists to prevent — so a target that resolves back
// to the pwd must be indistinguishable from no target at all, whichever way it was named.
// (The end-to-end half — that `--cwd .` and `--cwd <pwd>` actually RESOLVE to the pwd and so reach
// this case — lives in cli_test.go, where Deps.folderTarget runs.)
func TestBuildFolderEntriesTargetEqualToPwdIsTheCurrentFolderRow(t *testing.T) {
	const pwd = "/home/me/elsewhere" // not among the candidates, so the target row is reached
	entries, cursor := buildFolderEntries([]string{"KubeCoder", "Other"}, pwd, pwd, false)

	if cursor != 0 {
		t.Fatalf("cursor = %d, want 0: a target that IS the pwd must not move the highlight off the first candidate", cursor)
	}
	row := entries[len(entries)-1]
	if !row.isTarget {
		t.Fatalf("last entry = %+v, want the target row", row)
	}
	if row.display != "Current folder (/home/me/elsewhere)" {
		t.Errorf("label = %q, want the CURRENT-folder wording — the target IS the folder the operator is standing in", row.display)
	}
}

// WK-03 (reviewer Minor C): the work root /work as a candidate self-matches when the target is /work
// (workpath.Display("/work") == "/work" verbatim) — pre-highlighted, no target row.
func TestBuildFolderEntriesWorkRootSelfMatch(t *testing.T) {
	cands := []string{"/work", "KubeCoder"}
	entries, cursor := buildFolderEntries(cands, "/work", "/work", false)
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0 (the /work candidate self-matches)", cursor)
	}
	if len(entries) != len(cands) {
		t.Fatalf("entries len = %d, want %d (no target row on a self-match)", len(entries), len(cands))
	}
	if entries[0].launchCwd != "/work" {
		t.Errorf("entries[0].launchCwd = %q, want /work (sent verbatim, round-trips through ResolveLaunchCwd)", entries[0].launchCwd)
	}
}

// --- R2: --omit-current-folder ---

// The flag drops the appended CURRENT-folder row and nothing else: the candidates survive in order,
// the cursor stays on the first of them, and no row is left marked as the target.
func TestBuildFolderEntriesOmitCurrentFolderDropsTheRow(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder"}
	entries, cursor := buildFolderEntries(cands, "/work/Other", "/work/Other", true)

	if len(entries) != len(cands) || cursor != 0 {
		t.Fatalf("entries = %+v at cursor %d, want exactly the %d candidates at cursor 0", entries, cursor, len(cands))
	}
	for i, e := range entries {
		if e.display != cands[i] || e.isTarget {
			t.Errorf("entries[%d] = %+v, want the candidate %q with no target marker", i, e, cands[i])
		}
	}
}

// The flag suppresses the row it is NAMED after, not every target row: a target the operator is not
// standing in still becomes a pre-selected `Requested folder (…)` row. This is what keeps the flag
// composable with a `--cwd` naming another folder.
func TestBuildFolderEntriesOmitCurrentFolderKeepsTheRequestedRow(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/work/Scratch", "/work/Elsewhere", true)

	if len(entries) != 2 || cursor != 1 {
		t.Fatalf("entries = %+v at cursor %d, want the candidate plus the pre-selected requested-folder row", entries, cursor)
	}
	if entries[1].display != "Requested folder (Scratch)" || !entries[1].isTarget {
		t.Errorf("row = %+v, want the requested-folder row — the flag names the CURRENT-folder row only", entries[1])
	}
}

// A target that MATCHES a candidate has no appended row for the flag to drop: the candidate is
// pre-highlighted exactly as without it, and the candidate itself is never suppressed.
func TestBuildFolderEntriesOmitCurrentFolderLeavesAMatchAlone(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder"}
	entries, cursor := buildFolderEntries(cands, "/work/KubeCoder", "/work/KubeCoder", true)

	if len(entries) != len(cands) || cursor != 1 {
		t.Fatalf("entries = %+v at cursor %d, want the %d candidates with KubeCoder pre-highlighted", entries, cursor, len(cands))
	}
}

// The flag is honoured UNCONDITIONALLY (ruled): when the current-folder row would have been the tab's
// only row, the tab is left with no rows rather than the row surviving as a last-one special case.
// That empty tab is the state the New tab's empty state renders (tabapp).
func TestBuildFolderEntriesOmitCurrentFolderCanEmptyTheTab(t *testing.T) {
	entries, cursor := buildFolderEntries(nil, "/work/Other", "/work/Other", true)
	if len(entries) != 0 || cursor != 0 {
		t.Fatalf("entries = %+v at cursor %d, want no rows at cursor 0", entries, cursor)
	}
}

// PD-2: with NO candidates at all the result is exactly the target row at cursor 0 — the invariant
// behind "the New tab is never empty". With no candidates there is nothing for the cursor to sit on
// but the target row, so BOTH kinds of target land on index 0; only the label distinguishes them.
func TestBuildFolderEntriesNoCandidatesYieldsTheTargetRow(t *testing.T) {
	for _, tc := range []struct {
		name   string
		target string
		pwd    string
		want   string
	}{
		{"the target is the pwd", "/work/Other", "/work/Other", "Current folder (Other)"},
		{"the target is elsewhere", "/work/Other", "/work/Elsewhere", "Requested folder (Other)"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			entries, cursor := buildFolderEntries(nil, tc.target, tc.pwd, false)
			if len(entries) != 1 || cursor != 0 {
				t.Fatalf("entries = %+v at cursor %d, want exactly 1 row at cursor 0", entries, cursor)
			}
			if entries[0].display != tc.want || entries[0].launchCwd != tc.target {
				t.Errorf("row = %+v, want %q launching %q", entries[0], tc.want, tc.target)
			}
		})
	}
}

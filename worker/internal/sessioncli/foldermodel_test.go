package sessioncli

import (
	"testing"
)

// --- buildFolderEntries: the New tab's rows and its pre-selection rule (CT-09) ---

// WK-02: candidates render in discovery order with launchCwd == the candidate string and no target
// marker; when the target matches none of them, the target row is appended.
func TestBuildFolderEntriesOrderAndTargetRow(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder", "DesignAssistant"}
	entries, cursor := buildFolderEntries(cands, "/work/Other", false)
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
	entries, cursor := buildFolderEntries(cands, "/work/KubeCoder/worker", false)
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
	if _, cursor2 := buildFolderEntries(cands, "/work/KubeCoder", false); cursor2 != 1 {
		t.Errorf("cursor = %d, want 1 (KubeCoder is the second candidate)", cursor2)
	}
}

// A `--cwd` target that IS a candidate pre-highlights that candidate exactly like a pwd target: the
// target row exists only when nothing matched, so `requested` cannot conjure one.
func TestBuildFolderEntriesRequestedTargetMatchingACandidate(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder"}
	entries, cursor := buildFolderEntries(cands, "/work/KubeCoder", true)
	if cursor != 1 || len(entries) != 2 {
		t.Fatalf("entries = %+v at cursor %d, want the 2 candidates with KubeCoder pre-highlighted", entries, cursor)
	}
}

// WK-04: a non-candidate PWD target inside /work appends an UNSELECTED `Current folder (<rel>)` row
// whose label is /work-relative but whose launchCwd is the ABSOLUTE path; the cursor stays on
// candidate 0.
func TestBuildFolderEntriesPwdTargetInWork(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/work/Other", false)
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

// WK-04: a PWD target OUTSIDE /work renders verbatim in the label and launches the absolute path.
func TestBuildFolderEntriesPwdTargetOutsideWork(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/home/me", false)
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0", cursor)
	}
	last := entries[len(entries)-1]
	if last.display != "Current folder (/home/me)" || last.launchCwd != "/home/me" {
		t.Errorf("target row = %+v, want the absolute-verbatim current-folder form", last)
	}
}

// CT-09: a `--cwd` target that matches nothing becomes a PRE-SELECTED row labelled `Requested folder
// (…)`. Both halves matter: the pre-selection is what makes the flag do something, and the label is
// what keeps the one row the design pre-selects from claiming to be a folder the operator is not
// standing in. This is also what keeps `--cwd` live outside /work, where workpath.Display returns the
// path verbatim so no /work-relative candidate can ever match it.
func TestBuildFolderEntriesRequestedTargetIsPreSelectedAndLabelled(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder"}
	entries, cursor := buildFolderEntries(cands, "/home/me/scratch", true)
	if len(entries) != 3 {
		t.Fatalf("entries = %+v, want the 2 candidates plus the target row", entries)
	}
	if cursor != 2 {
		t.Errorf("cursor = %d, want 2 (the operator NAMED that folder, so its row is pre-selected)", cursor)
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

// A requested target INSIDE /work that matches no candidate keeps the /work-relative render in its
// label while still launching the absolute path.
func TestBuildFolderEntriesRequestedTargetInWork(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/work/Scratch", true)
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

// WK-03 (reviewer Minor C): the work root /work as a candidate self-matches when the target is /work
// (workpath.Display("/work") == "/work" verbatim) — pre-highlighted, no target row.
func TestBuildFolderEntriesWorkRootSelfMatch(t *testing.T) {
	cands := []string{"/work", "KubeCoder"}
	entries, cursor := buildFolderEntries(cands, "/work", false)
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

// PD-2: with NO candidates at all the result is exactly the target row at cursor 0 — the invariant
// behind "the New tab is never empty", for both kinds of target.
func TestBuildFolderEntriesNoCandidatesYieldsTheTargetRow(t *testing.T) {
	for _, tc := range []struct {
		name      string
		requested bool
		want      string
	}{
		{"pwd target", false, "Current folder (Other)"},
		{"--cwd target", true, "Requested folder (Other)"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			entries, cursor := buildFolderEntries(nil, "/work/Other", tc.requested)
			if len(entries) != 1 || cursor != 0 {
				t.Fatalf("entries = %+v at cursor %d, want exactly 1 row at cursor 0", entries, cursor)
			}
			if entries[0].display != tc.want || entries[0].launchCwd != "/work/Other" {
				t.Errorf("row = %+v, want %q launching /work/Other", entries[0], tc.want)
			}
		})
	}
}

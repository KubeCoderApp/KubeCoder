package sessioncli

import (
	"strings"
	"testing"

	tea "github.com/charmbracelet/bubbletea"
)

// --- TS-02: the launch-folder view ---

// folderApp builds the program STARTING on the launch-folder view over the given candidates, the way
// the create paths do (newFolderApp): the candidates are already resolved, so the view starts loaded.
func folderApp(cands []string, pwd string) sessionApp {
	entries, cursor := buildFolderEntries(cands, pwd)
	return newFolderApp(entries, cursor)
}

// TS-02-01 (WK-02): candidates render in discovery order, launchCwd == the candidate string,
// isCurrent=false; when the pwd matches none a current-folder row is appended (cursor 0).
func TestBuildFolderEntriesOrderAndCurrent(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder", "DesignAssistant"}
	entries, cursor := buildFolderEntries(cands, "/work/Other")
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0 (first candidate, not the current-folder row)", cursor)
	}
	// The first three rows are the candidates verbatim, in order.
	for i, c := range cands {
		if entries[i].display != c || entries[i].launchCwd != c || entries[i].isCurrent {
			t.Errorf("entries[%d] = %+v, want display/launchCwd %q non-current", i, entries[i], c)
		}
	}
	// A current-folder row is appended (pwd not a candidate).
	last := entries[len(entries)-1]
	if !last.isCurrent || last.launchCwd != "/work/Other" {
		t.Errorf("last entry = %+v, want the current-folder row launching the absolute pwd", last)
	}
}

// TS-02-02 (WK-03): when workpath.Display(pwd) matches a candidate, that candidate is pre-highlighted
// and NO current-folder row is appended.
func TestBuildFolderEntriesPreHighlightMatch(t *testing.T) {
	cands := []string{"KubeCoder/worker", "KubeCoder", "DesignAssistant"}
	entries, cursor := buildFolderEntries(cands, "/work/KubeCoder/worker")
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0 (the matching candidate KubeCoder/worker)", cursor)
	}
	if len(entries) != len(cands) {
		t.Fatalf("entries len = %d, want %d (no current-folder row when the pwd is a candidate)", len(entries), len(cands))
	}
	for _, e := range entries {
		if e.isCurrent {
			t.Errorf("entry %+v is a current-folder row; want none when the pwd matches a candidate", e)
		}
	}

	// A match on a non-first candidate pre-highlights its index.
	_, cursor2 := buildFolderEntries(cands, "/work/KubeCoder")
	if cursor2 != 1 {
		t.Errorf("cursor = %d, want 1 (KubeCoder is the second candidate)", cursor2)
	}
}

// TS-02-03 (WK-04): a non-candidate pwd inside /work appends a "Current folder (<rel>)" row whose
// label is /work-relative but whose launchCwd is the ABSOLUTE pwd; the cursor stays on candidate 0.
func TestBuildFolderEntriesCurrentFolderInWork(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/work/Other")
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0 (the first candidate, not the current-folder row)", cursor)
	}
	last := entries[len(entries)-1]
	if !last.isCurrent {
		t.Fatalf("last entry = %+v, want the synthetic current-folder row", last)
	}
	if last.display != "Current folder (Other)" {
		t.Errorf("current-folder label = %q, want %q (/work-relative)", last.display, "Current folder (Other)")
	}
	if last.launchCwd != "/work/Other" {
		t.Errorf("current-folder launchCwd = %q, want the ABSOLUTE pwd /work/Other", last.launchCwd)
	}
}

// TS-02-04 (WK-04): a pwd OUTSIDE /work renders verbatim in the label and launches the absolute path.
func TestBuildFolderEntriesCurrentFolderOutsideWork(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/home/me")
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0", cursor)
	}
	last := entries[len(entries)-1]
	if last.display != "Current folder (/home/me)" {
		t.Errorf("current-folder label = %q, want the absolute-verbatim form", last.display)
	}
	if last.launchCwd != "/home/me" {
		t.Errorf("current-folder launchCwd = %q, want /home/me (absolute verbatim)", last.launchCwd)
	}
}

// TS-02-08 (WK-03, reviewer Minor C): the work root /work as a candidate self-matches when pwd=/work
// (workpath.Display("/work") == "/work" verbatim) — pre-highlighted, no current-folder row.
func TestBuildFolderEntriesWorkRootSelfMatch(t *testing.T) {
	cands := []string{"/work", "KubeCoder"}
	entries, cursor := buildFolderEntries(cands, "/work")
	if cursor != 0 {
		t.Errorf("cursor = %d, want 0 (the /work candidate self-matches)", cursor)
	}
	if len(entries) != len(cands) {
		t.Fatalf("entries len = %d, want %d (no current-folder row on a self-match)", len(entries), len(cands))
	}
	if entries[0].launchCwd != "/work" {
		t.Errorf("entries[0].launchCwd = %q, want /work (sent verbatim, round-trips through ResolveLaunchCwd)", entries[0].launchCwd)
	}
}

// TS-02-05 (WK-02): Enter on the pre-highlighted candidate quits with a create in that row's
// launchCwd (the candidate string).
func TestFolderViewEnterChoosesPreHighlight(t *testing.T) {
	m := drive(folderApp([]string{"KubeCoder/worker", "KubeCoder"}, "/work/KubeCoder/worker"), "enter")
	if m.outcome.kind != outcomeCreate {
		t.Fatalf("outcome = %+v, want a create from the pre-highlighted candidate", m.outcome)
	}
	if m.outcome.cwd != "KubeCoder/worker" {
		t.Errorf("outcome.cwd = %q, want the candidate string KubeCoder/worker", m.outcome.cwd)
	}
}

// TS-02-07 (WK-02): Down then Enter advances the cursor and chooses the second row; the cursor moves
// with the vim aliases too and clamps at len-1 (the folder view shares the session view's keymap).
func TestFolderViewKeymapAndClamp(t *testing.T) {
	m := drive(folderApp([]string{"KubeCoder/worker", "KubeCoder"}, "/work/KubeCoder/worker"), "down", "enter")
	if m.outcome.cwd != "KubeCoder" {
		t.Fatalf("outcome.cwd = %q, want the second candidate KubeCoder", m.outcome.cwd)
	}

	// j moves down and k moves up, exactly as on the session view.
	jk := drive(folderApp([]string{"a", "b", "c"}, "/work/x"), "j", "j", "k", "enter")
	if jk.outcome.cwd != "b" {
		t.Errorf("outcome.cwd after j,j,k = %q, want b", jk.outcome.cwd)
	}

	// entries = [a, b, Current folder (x)]; cursor starts at 0, three Downs clamp at index 2.
	clamped := drive(folderApp([]string{"a", "b"}, "/work/x"), "down", "down", "down", "enter")
	if clamped.outcome.cwd != "/work/x" {
		t.Errorf("outcome.cwd = %q, want the last (current-folder) row's absolute pwd after clamping", clamped.outcome.cwd)
	}
}

// TS-02-06 (Q3) / CT-22: Esc and Ctrl+C on the FOLDER view each CANCEL the create — a different
// outcome from the session view's Esc, and one that carries no cwd, so it can never reach a Start.
func TestFolderViewCancel(t *testing.T) {
	for _, key := range []string{"esc", "ctrl+c"} {
		m := drive(folderApp([]string{"KubeCoder"}, "/work/x"), key)
		if m.outcome.kind != outcomeCancel {
			t.Errorf("%s: outcome = %+v, want outcomeCancel (the create is abandoned)", key, m.outcome)
		}
		if m.outcome.cwd != "" {
			t.Errorf("%s: outcome carries cwd %q; a cancel must carry nothing to start", key, m.outcome.cwd)
		}
	}
}

// Ctrl+A is inert on the folder view — a folder list has no all-folders view to toggle.
func TestFolderViewIgnoresCtrlA(t *testing.T) {
	m := drive(folderApp([]string{"KubeCoder", "Other"}, "/work/x"), "ctrl+a")
	if m.view != viewFolders || m.folders.cursor != 0 {
		t.Errorf("Ctrl+A changed the folder view (view=%v cursor=%d); want it ignored", m.view, m.folders.cursor)
	}
}

// reviewer Minor 1: with many candidates and a small viewport, the frame renders a windowed SUBSET of
// the rows (not all of them) with a scroll indicator, and the cancel footer stays.
func TestFolderFrameScrollWindowOnOverflow(t *testing.T) {
	m := tea.Model(folderApp([]string{"c0", "c1", "c2", "c3", "c4", "c5", "c6", "c7"}, "/work/Other"))

	// A small viewport forces windowing; then move the cursor down so the window scrolls off the top.
	m, _ = m.Update(tea.WindowSizeMsg{Height: 7})
	for i := 0; i < 6; i++ {
		m, _ = m.Update(keyMsg("down"))
	}
	view := m.(sessionApp).View()

	// The window is a strict subset: the first candidate has scrolled out of view, the selected row
	// is in view, and an up-scroll indicator marks the hidden rows above.
	if strings.Contains(view, "c0") {
		t.Errorf("frame = %q, want the first candidate windowed OUT once the cursor scrolls down", view)
	}
	if !strings.Contains(view, "c6") {
		t.Errorf("frame = %q, want the selected row c6 visible in the window", view)
	}
	if !strings.Contains(view, "↑") {
		t.Errorf("frame = %q, want an up-scroll indicator on overflow", view)
	}
	if !strings.Contains(view, folderFooter) {
		t.Errorf("frame = %q, want the cancel footer still present under windowing (Q3)", view)
	}
}

// reviewer Minor B: the footer surfaces the cancel key so Q3's hint is falsifiable, and the frame
// renders the candidate labels.
func TestFolderFrameFooterAndRows(t *testing.T) {
	view := folderApp([]string{"KubeCoder/worker", "KubeCoder"}, "/work/Other").View()
	if !strings.Contains(view, "esc") || !strings.Contains(view, "cancel") {
		t.Errorf("frame = %q, want a footer surfacing the cancel key (Q3)", view)
	}
	if !strings.Contains(view, "KubeCoder/worker") || !strings.Contains(view, "Current folder (Other)") {
		t.Errorf("frame = %q, want the candidate rows + the current-folder row rendered", view)
	}
}

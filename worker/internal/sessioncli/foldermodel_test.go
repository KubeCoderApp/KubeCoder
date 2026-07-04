package sessioncli

import (
	"strings"
	"testing"

	tea "github.com/charmbracelet/bubbletea"
)

// --- TS-02: the launch-folder picker model (headless) ---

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

// TS-02-05 (WK-02): Enter on the pre-highlighted candidate chooses that row (launchCwd is the
// candidate string) and quits.
func TestFolderModelEnterChoosesPreHighlight(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder/worker", "KubeCoder"}, "/work/KubeCoder/worker")
	final, err := scriptedRunner("enter")(newFolderModel(entries, cursor))
	if err != nil {
		t.Fatalf("runner: %v", err)
	}
	fm := final.(folderModel)
	if fm.quit {
		t.Error("quit = true, want false on Enter")
	}
	if fm.chosen == nil {
		t.Fatal("chosen = nil, want the pre-highlighted candidate")
	}
	if fm.chosen.launchCwd != "KubeCoder/worker" {
		t.Errorf("chosen.launchCwd = %q, want the candidate string KubeCoder/worker", fm.chosen.launchCwd)
	}
}

// TS-02-07 (WK-02): Down then Enter advances the cursor and chooses the second row (cursor movement
// works like pickerModel; it clamps at len-1).
func TestFolderModelDownThenEnter(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder/worker", "KubeCoder"}, "/work/KubeCoder/worker")
	final, err := scriptedRunner("down", "enter")(newFolderModel(entries, cursor))
	if err != nil {
		t.Fatalf("runner: %v", err)
	}
	fm := final.(folderModel)
	if fm.chosen == nil || fm.chosen.launchCwd != "KubeCoder" {
		t.Fatalf("chosen = %+v, want the second candidate KubeCoder", fm.chosen)
	}

	// Down past the end clamps at the last row.
	entries2, cursor2 := buildFolderEntries([]string{"a", "b"}, "/work/x")
	final2, _ := scriptedRunner("down", "down", "down", "enter")(newFolderModel(entries2, cursor2))
	fm2 := final2.(folderModel)
	// entries2 = [a, b, Current folder (x)]; cursor starts at 0, three Downs clamp at index 2.
	if fm2.chosen == nil || !fm2.chosen.isCurrent {
		t.Fatalf("chosen = %+v, want the last (current-folder) row after clamping", fm2.chosen)
	}
}

// TS-02-06 (Q3): Esc and Ctrl+C each cancel — quit=true, chosen=nil, the model quits.
func TestFolderModelCancel(t *testing.T) {
	for _, key := range []string{"esc", "ctrl+c"} {
		entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/work/x")
		final, err := scriptedRunner(key)(newFolderModel(entries, cursor))
		if err != nil {
			t.Fatalf("%s runner: %v", key, err)
		}
		fm := final.(folderModel)
		if !fm.quit {
			t.Errorf("%s: quit = false, want true (cancel)", key)
		}
		if fm.chosen != nil {
			t.Errorf("%s: chosen = %+v, want nil (no choice on cancel)", key, fm.chosen)
		}
	}
}

// reviewer Minor 1: with many candidates and a small viewport (a tea.WindowSizeMsg), View() renders
// a windowed SUBSET of the rows (not all of them) with a scroll indicator, and the cancel footer
// stays. Drives the model headlessly through Update so window()'s overflow branch is exercised.
func TestFolderModelViewScrollWindowOnOverflow(t *testing.T) {
	cands := []string{"c0", "c1", "c2", "c3", "c4", "c5", "c6", "c7"}
	entries, cursor := buildFolderEntries(cands, "/work/Other") // 8 candidates + a current-folder row
	m := tea.Model(newFolderModel(entries, cursor))

	// A small viewport forces windowing; then move the cursor down so the window scrolls off the top.
	m, _ = m.Update(tea.WindowSizeMsg{Height: 7})
	for i := 0; i < 6; i++ {
		m, _ = m.Update(keyMsg("down"))
	}

	view := m.(folderModel).View()

	// The window is a strict subset: the first candidate has scrolled out of view, the selected row
	// is in view, and an up-scroll indicator marks the hidden rows above.
	if strings.Contains(view, "c0") {
		t.Errorf("View() = %q, want the first candidate windowed OUT once the cursor scrolls down", view)
	}
	if !strings.Contains(view, "c6") {
		t.Errorf("View() = %q, want the selected row c6 visible in the window", view)
	}
	if !strings.Contains(view, "↑") {
		t.Errorf("View() = %q, want an up-scroll indicator on overflow", view)
	}
	if !strings.Contains(view, "esc") || !strings.Contains(view, "cancel") {
		t.Errorf("View() = %q, want the cancel footer still present under windowing (Q3)", view)
	}
}

// reviewer Minor B: the footer surfaces the cancel key so Q3's hint is falsifiable, and the View
// renders the candidate labels.
func TestFolderModelViewFooterAndRows(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder/worker", "KubeCoder"}, "/work/Other")
	view := newFolderModel(entries, cursor).View()
	if !strings.Contains(view, "esc") || !strings.Contains(view, "cancel") {
		t.Errorf("View() = %q, want a footer surfacing the cancel key (Q3)", view)
	}
	if !strings.Contains(view, "KubeCoder/worker") || !strings.Contains(view, "Current folder (Other)") {
		t.Errorf("View() = %q, want the candidate rows + the current-folder row rendered", view)
	}
}

// TS-05-02 (WK-05): the folder-picker frame is padded with a blank line at the top AND a blank line
// at the bottom. Inspects the RAW View() string: a leading "\n" and a trailing "\n\n" (the footer's
// newline + the bottom-pad blank line).
func TestFolderModelViewPadsTopAndBottom(t *testing.T) {
	entries, cursor := buildFolderEntries([]string{"KubeCoder"}, "/work/Other")
	out := newFolderModel(entries, cursor).View()
	if !strings.HasPrefix(out, "\n") {
		t.Errorf("View() must begin with a blank line (top pad); got %q", out)
	}
	if !strings.HasSuffix(out, "\n\n") {
		t.Errorf("View() must end with a blank line after the footer (bottom pad); got %q", out)
	}
}

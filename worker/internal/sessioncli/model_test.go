package sessioncli

import (
	"io"
	"strings"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/lipgloss"
	"github.com/charmbracelet/x/exp/teatest"
	"github.com/muesli/termenv"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// fixedNow is the reference instant the model-view tests humanize against.
var fixedNow = time.Date(2026, 6, 20, 12, 0, 0, 0, time.UTC)

// modelWith builds a pickerModel from the given entries with a fixed humanizer now.
func modelWith(entries []entry) pickerModel {
	m := newPickerModel(entries)
	m.now = fixedNow
	return m
}

// drive feeds the scripted key strings into the model via Update, stopping at the first quit.
func drive(m pickerModel, keys ...string) pickerModel {
	var cur tea.Model = m
	for _, k := range keys {
		next, cmd := cur.Update(keyMsg(k))
		cur = next
		if isQuit(cmd) {
			break
		}
	}
	return cur.(pickerModel)
}

// TS-04-01: buildEntries orders [b(newer), a(older), Start new], cursor pre-selected at 0.
func TestBuildEntriesOrderingAndPreselect(t *testing.T) {
	entries := buildEntries(twoSessions(), testPwd)
	if len(entries) != 3 {
		t.Fatalf("entries = %d, want 3", len(entries))
	}
	if entries[0].label != "b" || entries[1].label != "a" {
		t.Errorf("order = [%s,%s], want [b,a] (most-recent first)", entries[0].label, entries[1].label)
	}
	if entries[2].label != startNewLabel || !entries[2].isSynthetic {
		t.Errorf("last entry = %+v, want synthetic %q", entries[2], startNewLabel)
	}
	m := newPickerModel(entries)
	if m.cursor != 0 {
		t.Errorf("cursor = %d, want 0 (first pre-selected)", m.cursor)
	}
}

// TS-04-02: empty list -> ["Exit","Start new session"], Exit at index 0 (pre-selected).
func TestBuildEntriesEmptyExitFirst(t *testing.T) {
	entries := buildEntries(contracts.SessionListResponse{}, "")
	if len(entries) != 2 {
		t.Fatalf("entries = %d, want 2", len(entries))
	}
	if entries[0].label != exitLabel || entries[0].action != actionExit {
		t.Errorf("entries[0] = %+v, want Exit", entries[0])
	}
	if entries[1].label != startNewLabel || entries[1].action != actionStartnew {
		t.Errorf("entries[1] = %+v, want Start new session", entries[1])
	}
}

// TS-04-03: Update up clamps at 0; down then enter chooses entry a (index 1).
func TestUpdateKeymapClampAndChoose(t *testing.T) {
	entries := buildEntries(twoSessions(), testPwd)

	// up at the top clamps to 0.
	up := drive(modelWith(entries), "up")
	if up.cursor != 0 {
		t.Errorf("cursor after up = %d, want 0 (clamped)", up.cursor)
	}

	// down then enter: cursor moves to 1 and chosen is entry a.
	chosen := drive(modelWith(entries), "down", "enter")
	if chosen.cursor != 1 {
		t.Errorf("cursor = %d, want 1", chosen.cursor)
	}
	if chosen.chosen == nil || chosen.chosen.target != "a" {
		t.Errorf("chosen = %+v, want entry a", chosen.chosen)
	}
	if chosen.quit {
		t.Errorf("quit should be false on Enter")
	}
}

// down past the last clamps at len-1 (k/j aliases move too).
func TestUpdateDownClampAndVimKeys(t *testing.T) {
	entries := buildEntries(twoSessions(), testPwd) // 3 entries
	m := drive(modelWith(entries), "down", "down", "down", "down")
	if m.cursor != 2 {
		t.Errorf("cursor = %d, want 2 (clamped at len-1)", m.cursor)
	}
	// j moves down, k moves up.
	jk := drive(modelWith(entries), "j", "j", "k")
	if jk.cursor != 1 {
		t.Errorf("cursor after j,j,k = %d, want 1", jk.cursor)
	}
}

// TS-04-07: Esc sets quit, no chosen.
func TestUpdateEscSetsQuit(t *testing.T) {
	m := drive(modelWith(buildEntries(twoSessions(), testPwd)), "esc")
	if !m.quit {
		t.Errorf("quit = false, want true on Esc")
	}
	if m.chosen != nil {
		t.Errorf("chosen = %+v, want nil on Esc", m.chosen)
	}
}

// TS-04-08: the selected session row carries the chevron + bold + accent; the metadata line is
// the ` · `-joined humanized-time + cwd; an unselected row indents (no chevron).
func TestViewSelectedRowStyleAndMetadata(t *testing.T) {
	// Force a known color profile so the accent ANSI sequence is deterministic.
	defer lipgloss.SetColorProfile(lipgloss.ColorProfile())
	lipgloss.SetColorProfile(termenv.TrueColor)

	entries := buildEntries(twoSessions(), testPwd) // [b(newer), a(older), Start new]
	m := modelWith(entries)                         // cursor 0 -> b selected
	out := m.View()

	lines := strings.Split(strings.TrimRight(out, "\n"), "\n")
	// First line is b's title (selected): chevron + accent + bold.
	if !strings.Contains(lines[0], chevron) {
		t.Errorf("selected title line %q must carry the chevron %q", lines[0], chevron)
	}
	if !strings.Contains(lines[0], "\x1b[") {
		t.Errorf("selected title line %q must carry styling (bold/accent ANSI)", lines[0])
	}
	if !strings.Contains(lines[0], "b") {
		t.Errorf("selected title line %q must show the session title b", lines[0])
	}
	// Second line is b's metadata: humanized last-activity (b is newer = 0h ago at fixedNow ->
	// "just now"? b's LastActivity is 2026-06-19T12:00, fixedNow 2026-06-20T12:00 = 1 day ago) and cwd.
	meta := lines[1]
	if !strings.Contains(meta, " · ") {
		t.Errorf("metadata line %q must be ` · `-joined", meta)
	}
	if !strings.Contains(meta, "1 day ago") || !strings.Contains(meta, "proj") {
		t.Errorf("metadata line %q must carry humanized last-activity + cwd", meta)
	}
	// TS-08-02 (WK-12 render-vs-stored): the stored cwd is /work/proj; the rendered metadata shows
	// the displayCwd transform ("proj", the literal "/work/" prefix stripped) and does NOT carry
	// the absolute /work/proj — proving the transform ran, not a relative stored value. The entry's
	// STORED cwd field stays absolute (display-only; the filter/launch keep the canonical form).
	if strings.Contains(meta, "/work/proj") {
		t.Errorf("metadata line %q must NOT carry the absolute /work/proj (displayCwd must strip /work/)", meta)
	}
	if entries[0].cwd != testPwd {
		t.Errorf("stored cwd = %q, want the absolute %q (display is non-destructive)", entries[0].cwd, testPwd)
	}

	// An unselected row (a, lines[3]) indents under the chevron and carries no chevron rune.
	unselected := lines[3]
	if strings.Contains(unselected, strings.TrimSpace(chevron)) {
		t.Errorf("unselected title line %q must NOT carry the chevron rune", unselected)
	}
	if !strings.HasPrefix(unselected, chevronBlank) {
		t.Errorf("unselected title line %q must indent by the chevron width", unselected)
	}
}

// TS-04-09: a synthetic row renders as a single bold line with no metadata line.
func TestViewSyntheticSingleLine(t *testing.T) {
	defer lipgloss.SetColorProfile(lipgloss.ColorProfile())
	lipgloss.SetColorProfile(termenv.TrueColor)

	entries := buildEntries(contracts.SessionListResponse{}, "") // [Exit, Start new]
	m := modelWith(entries)
	out := m.View()

	lines := strings.Split(strings.TrimRight(out, "\n"), "\n")
	// Two synthetic rows separated by a blank line => exactly 3 lines.
	if len(lines) != 3 {
		t.Fatalf("synthetic view lines = %d (%q), want 3 (two single-line rows + a blank separator)", len(lines), lines)
	}
	if !strings.Contains(lines[0], exitLabel) {
		t.Errorf("line 0 = %q, want the Exit row", lines[0])
	}
	if lines[1] != "" {
		t.Errorf("line 1 = %q, want a blank separator", lines[1])
	}
	if !strings.Contains(lines[2], startNewLabel) {
		t.Errorf("line 2 = %q, want the Start row", lines[2])
	}
}

// TS-04-11: the title is the summary when present, else the session name.
func TestEntryTitleSummaryOrName(t *testing.T) {
	summary := "fix the bug"
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "claude", Cwd: testPwd, LastActivityAt: fixedNow, Summary: &summary},
		{Name: "claude-2", Cwd: testPwd, LastActivityAt: fixedNow.Add(-time.Hour)},
	}}
	entries := buildEntries(resp, testPwd)
	if got := entries[0].title(); got != summary {
		t.Errorf("entries[0].title() = %q, want the summary %q", got, summary)
	}
	if got := entries[1].title(); got != "claude-2" {
		t.Errorf("entries[1].title() = %q, want the name claude-2", got)
	}
}

// TS-04-10: when entries exceed the viewport height, scroll indicators appear and the windowed
// slice keeps the selected row visible.
func TestViewScrollIndicatorsOnOverflow(t *testing.T) {
	var views []contracts.SessionView
	for i := 0; i < 8; i++ {
		views = append(views, contracts.SessionView{
			Name: string(rune('a' + i)), Cwd: testPwd,
			LastActivityAt: fixedNow.Add(-time.Duration(i) * time.Hour),
		})
	}
	entries := buildEntries(contracts.SessionListResponse{Sessions: views}, testPwd)
	m := modelWith(entries)
	m.height = 8 // small viewport -> overflow

	// Cursor near the bottom: drive down several times.
	m = drive(m, "down", "down", "down", "down", "down", "down")
	out := m.View()
	if !strings.Contains(out, "↓") && !strings.Contains(out, "↑") {
		t.Errorf("view %q must carry a scroll indicator on overflow", out)
	}
	// The selected row's title must be within the rendered window.
	sel := entries[m.cursor].title()
	if !strings.Contains(out, sel) {
		t.Errorf("view must show the selected row %q; got %q", sel, out)
	}
}

// TS-04-12: two View() calls on the same state return independent full frames (the in-place
// redraw invariant — the model never emits cumulative history).
func TestViewIndependentFrames(t *testing.T) {
	m := modelWith(buildEntries(twoSessions(), testPwd))
	first := m.View()
	second := m.View()
	if first != second {
		t.Errorf("two renders of the same state must be identical full frames:\n%q\n%q", first, second)
	}
}

// TS-04-12: drive the model through the REAL Bubble Tea program (teatest) headlessly — down then
// enter — and assert the program finishes with the expected choice and that the renderer emitted
// the entries. The teatest harness uses the standard in-place renderer (no real terminal), so a
// clean finish proves the model integrates with the program runner (the in-place repaint itself
// is an LV-01 check on a real terminal).
func TestPickerProgramTeatest(t *testing.T) {
	m := modelWith(buildEntries(twoSessions(), testPwd)) // [b, a, Start new]
	tm := teatest.NewTestModel(t, m, teatest.WithInitialTermSize(80, 24))

	tm.Send(tea.KeyMsg{Type: tea.KeyDown})
	tm.Send(tea.KeyMsg{Type: tea.KeyEnter})

	final := tm.FinalModel(t, teatest.WithFinalTimeout(3*time.Second))
	pm := final.(pickerModel)
	if pm.chosen == nil || pm.chosen.target != "a" {
		t.Fatalf("final chosen = %+v, want entry a (down then enter)", pm.chosen)
	}
	if pm.quit {
		t.Errorf("quit should be false after Enter")
	}

	out, err := io.ReadAll(tm.FinalOutput(t, teatest.WithFinalTimeout(3*time.Second)))
	if err != nil {
		t.Fatalf("read final output: %v", err)
	}
	if !strings.Contains(string(out), "b") || !strings.Contains(string(out), "a") {
		t.Errorf("program output must have rendered the session titles; got %q", out)
	}
}

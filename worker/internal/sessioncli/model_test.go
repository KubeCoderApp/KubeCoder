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

// modelWith builds a pickerModel directly from the given entries with a fixed humanizer now (the
// render/keymap tests set their entries explicitly; the Ctrl+A toggle tests build via
// newPickerModel(resp, pwd) so resp/pwd are populated for the rebuild).
func modelWith(entries []entry) pickerModel {
	return pickerModel{
		entries: entries,
		cursor:  0,
		styles:  newStyleSet(),
		now:     fixedNow,
	}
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
	entries := buildEntries(twoSessions(), testPwd, nil)
	if len(entries) != 3 {
		t.Fatalf("entries = %d, want 3", len(entries))
	}
	if entries[0].label != "b" || entries[1].label != "a" {
		t.Errorf("order = [%s,%s], want [b,a] (most-recent first)", entries[0].label, entries[1].label)
	}
	if entries[2].label != startNewLabel || !entries[2].isSynthetic {
		t.Errorf("last entry = %+v, want synthetic %q", entries[2], startNewLabel)
	}
	m := newPickerModel(twoSessions(), testPwd, nil)
	if m.cursor != 0 {
		t.Errorf("cursor = %d, want 0 (first pre-selected)", m.cursor)
	}
	if len(m.entries) != 3 {
		t.Errorf("model entries = %d, want 3 (cwd-scoped: b, a, Start new)", len(m.entries))
	}
}

// TS-04-02: empty list -> ["Exit","Start new session"], Exit at index 0 (pre-selected).
func TestBuildEntriesEmptyExitFirst(t *testing.T) {
	entries := buildEntries(contracts.SessionListResponse{}, "", nil)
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
	entries := buildEntries(twoSessions(), testPwd, nil)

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
	entries := buildEntries(twoSessions(), testPwd, nil) // 3 entries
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
	m := drive(modelWith(buildEntries(twoSessions(), testPwd, nil)), "esc")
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

	entries := buildEntries(twoSessions(), testPwd, nil) // [b(newer), a(older), Start new]
	m := modelWith(entries)                              // cursor 0 -> b selected
	out := m.View()

	// TrimRight drops the trailing bottom-pad blank line; the leading top-pad blank line (WK-05)
	// stays, so lines[0] is blank and the rendered rows start at lines[1].
	lines := strings.Split(strings.TrimRight(out, "\n"), "\n")
	if lines[0] != "" {
		t.Errorf("line 0 = %q, want the top-pad blank line", lines[0])
	}
	// lines[1] is b's title (selected): chevron + accent + bold.
	if !strings.Contains(lines[1], chevron) {
		t.Errorf("selected title line %q must carry the chevron %q", lines[1], chevron)
	}
	if !strings.Contains(lines[1], "\x1b[") {
		t.Errorf("selected title line %q must carry styling (bold/accent ANSI)", lines[1])
	}
	if !strings.Contains(lines[1], "b") {
		t.Errorf("selected title line %q must show the session title b", lines[1])
	}
	// lines[2] is b's metadata: humanized last-activity (b is newer = 0h ago at fixedNow ->
	// "just now"? b's LastActivity is 2026-06-19T12:00, fixedNow 2026-06-20T12:00 = 1 day ago) and cwd.
	meta := lines[2]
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

	// An unselected row (a, lines[4] after the top pad) indents under the chevron and carries no
	// chevron rune.
	unselected := lines[4]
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

	entries := buildEntries(contracts.SessionListResponse{}, "", nil) // [Exit, Start new]
	m := modelWith(entries)
	out := m.View()

	// TrimRight drops the trailing bottom-pad blank line; the leading top-pad blank line (WK-05)
	// stays. So: top-pad blank, the Exit row, a blank separator, the Start row, the Ctrl+A footer
	// => 5 lines.
	lines := strings.Split(strings.TrimRight(out, "\n"), "\n")
	if len(lines) != 5 {
		t.Fatalf("synthetic view lines = %d (%q), want 5 (top pad + two single-line rows + a blank separator + the footer)", len(lines), lines)
	}
	if lines[0] != "" {
		t.Errorf("line 0 = %q, want the top-pad blank line", lines[0])
	}
	if !strings.Contains(lines[1], exitLabel) {
		t.Errorf("line 1 = %q, want the Exit row", lines[1])
	}
	if lines[2] != "" {
		t.Errorf("line 2 = %q, want a blank separator", lines[2])
	}
	if !strings.Contains(lines[3], startNewLabel) {
		t.Errorf("line 3 = %q, want the Start row", lines[3])
	}
	if !strings.Contains(lines[4], "ctrl+a") {
		t.Errorf("line 4 = %q, want the Ctrl+A toggle footer", lines[4])
	}
}

// TS-04-11: the title is the summary when present, else the session name.
func TestEntryTitleSummaryOrName(t *testing.T) {
	summary := "fix the bug"
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "claude", Cwd: testPwd, LastActivityAt: fixedNow, Summary: &summary},
		{Name: "claude-2", Cwd: testPwd, LastActivityAt: fixedNow.Add(-time.Hour)},
	}}
	entries := buildEntries(resp, testPwd, nil)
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
	entries := buildEntries(contracts.SessionListResponse{Sessions: views}, testPwd, nil)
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

// --- slice 047: the Ctrl+A all-folders toggle (TS-11) ---

// labelsOf returns the entry labels (for asserting the toggled list contents).
func labelsOf(entries []entry) []string {
	out := make([]string, 0, len(entries))
	for _, e := range entries {
		out = append(out, e.label)
	}
	return out
}

// TS-11-01: the picker default is cwd-scoped (lists only the calling cwd's session).
func TestPickerDefaultCwdScoped(t *testing.T) {
	m := newPickerModel(twoDirSessions(), "/work/a", nil)
	// entries: [in-a, Start new] — the /work/b session is NOT listed by default.
	got := labelsOf(m.entries)
	for _, l := range got {
		if l == "in-b" {
			t.Errorf("default picker listed the cross-folder session %q; want cwd-scoped only %v", l, got)
		}
	}
	if len(m.entries) != 2 || m.entries[0].label != "in-a" {
		t.Errorf("entries = %v, want [in-a, Start new] (cwd-scoped, D082)", got)
	}
}

// TS-11-02: Ctrl+A expands the entry list to BOTH folders' running sessions.
func TestPickerCtrlAExpandsAllFolders(t *testing.T) {
	m := newPickerModel(twoDirSessions(), "/work/a", nil)
	expanded := drive(m, "ctrl+a")
	if !expanded.allFolders {
		t.Error("allFolders = false after Ctrl+A, want true")
	}
	got := labelsOf(expanded.entries)
	hasA, hasB := false, false
	for _, l := range got {
		if l == "in-a" {
			hasA = true
		}
		if l == "in-b" {
			hasB = true
		}
	}
	if !hasA || !hasB {
		t.Errorf("expanded entries = %v, want BOTH in-a and in-b (all folders, WK-14)", got)
	}
}

// TS-11-03: after Ctrl+A, selecting a cross-folder (/work/b) session routes activate to
// OpenExisting(name) (opening in that session's OWN cwd from the registry, not Pwd).
func TestPickerCrossFolderOpensOwnCwd(t *testing.T) {
	at := time.Now()
	// in-b is newer, so after the all-folders sort it is first (cursor 0). Pwd is /work/a.
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "in-a", State: contracts.SessionStateRunning, Cwd: "/work/a", LastActivityAt: at.Add(-time.Hour)},
		{Name: "in-b", State: contracts.SessionStateRunning, Cwd: "/work/b", LastActivityAt: at},
	}}
	client := &fakeClient{listResp: resp, openDeliverable: true}
	var attached []string
	// Ctrl+A expands; in-b is the most-recent so cursor 0; Enter chooses it.
	d, out, _ := smartDeps(client, &attached, TransportAuto, "ctrl+a", "enter")
	d.Pwd = "/work/a"
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "in-b" {
		t.Errorf("OpenExisting calls = %v, want [in-b] (cross-folder pick via Ctrl+A opens by name)", client.openCalls)
	}
	if !strings.Contains(out.String(), "Opening session \"in-b\" in VS Code") {
		t.Errorf("stdout = %q, want the confirmation for in-b", out.String())
	}
}

// The View footer surfaces the Ctrl+A toggle and reflects its current state (cwd-scoped advertises
// "all folders"; expanded advertises "this folder only").
func TestPickerFooterReflectsToggleState(t *testing.T) {
	m := newPickerModel(twoDirSessions(), "/work/a", nil)
	if !strings.Contains(m.View(), "ctrl+a · all folders") {
		t.Errorf("cwd-scoped footer = %q, want it to advertise `ctrl+a · all folders`", m.View())
	}
	expanded := drive(m, "ctrl+a")
	if !strings.Contains(expanded.View(), "ctrl+a · this folder only") {
		t.Errorf("expanded footer = %q, want it to advertise `ctrl+a · this folder only`", expanded.View())
	}
}

// TS-11-04: Ctrl+A twice toggles back to the cwd-scoped view.
func TestPickerCtrlAToggleBack(t *testing.T) {
	m := newPickerModel(twoDirSessions(), "/work/a", nil)
	back := drive(m, "ctrl+a", "ctrl+a")
	if back.allFolders {
		t.Error("allFolders = true after two Ctrl+A presses, want false (toggled back)")
	}
	got := labelsOf(back.entries)
	for _, l := range got {
		if l == "in-b" {
			t.Errorf("after toggling back the picker listed the cross-folder session %q; want cwd-scoped %v", l, got)
		}
	}
}

// TS-04-12: two View() calls on the same state return independent full frames (the in-place
// redraw invariant — the model never emits cumulative history).
func TestViewIndependentFrames(t *testing.T) {
	m := modelWith(buildEntries(twoSessions(), testPwd, nil))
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
	m := modelWith(buildEntries(twoSessions(), testPwd, nil)) // [b, a, Start new]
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

// TS-05-01 (WK-05): the picker frame is padded with a blank line at the top AND a blank line at the
// bottom. The assertion inspects the RAW View() string (no TrimRight, which would strip the bottom
// pad): a leading "\n" and a trailing "\n\n" (the footer's newline + the bottom-pad blank line).
func TestPickerViewPadsTopAndBottom(t *testing.T) {
	m := modelWith(buildEntries(twoSessions(), testPwd, nil))
	out := m.View()
	if !strings.HasPrefix(out, "\n") {
		t.Errorf("View() must begin with a blank line (top pad); got %q", out)
	}
	if !strings.HasSuffix(out, "\n\n") {
		t.Errorf("View() must end with a blank line after the footer (bottom pad); got %q", out)
	}
}

// TS-01-05 (WK-01): buildEntries / buildAllFolderEntries exclude an already-attached name while the
// non-attached names survive (the unit-level filter proof, independent of the model).
func TestBuildersFilterAttachedNames(t *testing.T) {
	attached := map[string]bool{"b": true}
	// cwd view: b hidden -> [a, Start new].
	entries := buildEntries(twoSessions(), testPwd, attached)
	if got := labelsOf(entries); len(entries) != 2 || entries[0].label != "a" || entries[1].label != startNewLabel {
		t.Fatalf("buildEntries = %v, want [a, Start new] (attached b filtered)", got)
	}
	// all-folders view: b hidden, a survives.
	all := buildAllFolderEntries(twoSessions(), attached)
	got := labelsOf(all)
	hasA, hasB := false, false
	for _, l := range got {
		if l == "a" {
			hasA = true
		}
		if l == "b" {
			hasB = true
		}
	}
	if hasB {
		t.Errorf("buildAllFolderEntries = %v, must NOT list the attached session b", got)
	}
	if !hasA {
		t.Errorf("buildAllFolderEntries = %v, want the non-attached a present", got)
	}
}

// TS-01-03 (WK-01): a session hidden in the cwd view because it is attached stays hidden after Ctrl+A
// expands to the all-folders view (the toggle rebuild re-applies m.attached).
func TestPickerCtrlAKeepsAttachedFilter(t *testing.T) {
	at := time.Now()
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "in-a", State: contracts.SessionStateRunning, Cwd: "/work/a", LastActivityAt: at},
		{Name: "in-b", State: contracts.SessionStateRunning, Cwd: "/work/b", LastActivityAt: at.Add(-time.Hour)},
	}}
	attached := map[string]bool{"in-a": true}
	m := newPickerModel(resp, "/work/a", attached)
	// cwd view: in-a is attached -> hidden (the cwd list is empty -> Exit/Start new fallback).
	for _, l := range labelsOf(m.entries) {
		if l == "in-a" {
			t.Fatalf("cwd view listed the attached session in-a: %v", labelsOf(m.entries))
		}
	}
	expanded := drive(m, "ctrl+a")
	got := labelsOf(expanded.entries)
	hasA, hasB := false, false
	for _, l := range got {
		if l == "in-a" {
			hasA = true
		}
		if l == "in-b" {
			hasB = true
		}
	}
	if hasA {
		t.Errorf("all-folders view reintroduced the attached session in-a: %v", got)
	}
	if !hasB {
		t.Errorf("all-folders view = %v, want the non-attached cross-folder in-b present", got)
	}
}

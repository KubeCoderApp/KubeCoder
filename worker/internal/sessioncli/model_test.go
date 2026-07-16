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

// fixedNow is the reference instant the view tests humanize against.
var fixedNow = time.Date(2026, 6, 20, 12, 0, 0, 0, time.UTC)

// appWith builds the program on the session view from the given rows with a fixed humanizer now (the
// render/keymap tests set their rows explicitly; the Ctrl+A toggle tests build via newSessionView so
// resp/pwd are populated for the rebuild).
func appWith(entries []entry) sessionApp {
	return sessionApp{
		view:     viewSessions,
		sessions: sessionView{entries: entries, cursor: 0, now: fixedNow},
		styles:   newStyleSet(),
	}
}

// appOn builds the program on the session view over the full list scoped to pwd (so Ctrl+A can
// rebuild from the held response).
func appOn(resp contracts.SessionListResponse, pwd string, attached map[string]bool) sessionApp {
	return sessionApp{
		view:     viewSessions,
		sessions: newSessionView(resp, pwd, attached, fixedNow),
		styles:   newStyleSet(),
	}
}

// drive feeds the scripted keys into the program, executing any command it returns (so a view
// transition's candidate fetch lands) and stopping at the first quit.
func drive(m sessionApp, keys ...string) sessionApp {
	final, err := scriptedRunner(keys...)(m)
	if err != nil {
		panic(err)
	}
	return final.(sessionApp)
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
	v := newSessionView(twoSessions(), testPwd, nil, fixedNow)
	if v.cursor != 0 {
		t.Errorf("cursor = %d, want 0 (first pre-selected)", v.cursor)
	}
	if len(v.entries) != 3 {
		t.Errorf("view entries = %d, want 3 (cwd-scoped: b, a, Start new)", len(v.entries))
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

// TS-04-03: up clamps at 0; down then enter chooses entry a (index 1) and quits with an open outcome.
func TestSessionViewKeymapClampAndChoose(t *testing.T) {
	entries := buildEntries(twoSessions(), testPwd, nil)

	// up at the top clamps to 0.
	up := drive(appWith(entries), "up")
	if up.sessions.cursor != 0 {
		t.Errorf("cursor after up = %d, want 0 (clamped)", up.sessions.cursor)
	}

	// down then enter: cursor moves to 1 and the outcome opens entry a.
	chosen := drive(appWith(entries), "down", "enter")
	if chosen.sessions.cursor != 1 {
		t.Errorf("cursor = %d, want 1", chosen.sessions.cursor)
	}
	if chosen.outcome.kind != outcomeOpen || chosen.outcome.name != "a" {
		t.Errorf("outcome = %+v, want an open of session a", chosen.outcome)
	}
}

// down past the last clamps at len-1 (the k/j vim aliases move too — a rewrite that kept only the
// arrows would break no other test, so pin the whole keymap here).
func TestSessionViewDownClampAndVimKeys(t *testing.T) {
	entries := buildEntries(twoSessions(), testPwd, nil) // 3 entries
	m := drive(appWith(entries), "down", "down", "down", "down")
	if m.sessions.cursor != 2 {
		t.Errorf("cursor = %d, want 2 (clamped at len-1)", m.sessions.cursor)
	}
	// j moves down, k moves up.
	jk := drive(appWith(entries), "j", "j", "k")
	if jk.sessions.cursor != 1 {
		t.Errorf("cursor after j,j,k = %d, want 1", jk.sessions.cursor)
	}
}

// TS-04-07 / CT-22: Esc and Ctrl+C on the SESSION view close doing nothing — outcomeExit, no open.
func TestSessionViewEscExits(t *testing.T) {
	for _, key := range []string{"esc", "ctrl+c"} {
		m := drive(appWith(buildEntries(twoSessions(), testPwd, nil)), key)
		if m.outcome.kind != outcomeExit {
			t.Errorf("%s: outcome = %+v, want outcomeExit (declined to pick)", key, m.outcome)
		}
		if m.outcome.name != "" {
			t.Errorf("%s: outcome names %q, want no session to open", key, m.outcome.name)
		}
	}
}

// The synthetic Exit row closes doing nothing (the empty-list fallback's reflexive Enter).
func TestSessionViewExitRowChoosesNothing(t *testing.T) {
	m := drive(appWith(buildEntries(contracts.SessionListResponse{}, "", nil)), "enter")
	if m.outcome.kind != outcomeExit {
		t.Errorf("outcome = %+v, want outcomeExit from the pre-selected Exit row", m.outcome)
	}
}

// TS-04-08: the selected session row carries the chevron + bold + accent; the metadata line is the
// ` · `-joined humanized-time + cwd; an unselected row indents (no chevron). The frame's FIRST line
// is a rendered row — there is no leading pad (finding (a)).
func TestSessionFrameSelectedRowStyleAndMetadata(t *testing.T) {
	// Force a known color profile so the accent ANSI sequence is deterministic.
	defer lipgloss.SetColorProfile(lipgloss.ColorProfile())
	lipgloss.SetColorProfile(termenv.TrueColor)

	entries := buildEntries(twoSessions(), testPwd, nil) // [b(newer), a(older), Start new]
	m := appWith(entries)                                // cursor 0 -> b selected
	lines := strings.Split(m.View(), "\n")

	// lines[0] is b's title (selected): chevron + accent + bold, with no pad line above it.
	if !strings.Contains(lines[0], chevron) {
		t.Errorf("selected title line %q must carry the chevron %q as the frame's FIRST line", lines[0], chevron)
	}
	if !strings.Contains(lines[0], "\x1b[") {
		t.Errorf("selected title line %q must carry styling (bold/accent ANSI)", lines[0])
	}
	if !strings.Contains(lines[0], "b") {
		t.Errorf("selected title line %q must show the session title b", lines[0])
	}
	// lines[1] is b's metadata: b's LastActivity is 2026-06-19T12:00, fixedNow 2026-06-20T12:00.
	meta := lines[1]
	if !strings.Contains(meta, " · ") {
		t.Errorf("metadata line %q must be ` · `-joined", meta)
	}
	if !strings.Contains(meta, "1 day ago") || !strings.Contains(meta, "proj") {
		t.Errorf("metadata line %q must carry humanized last-activity + cwd", meta)
	}
	// TS-08-02 (WK-12 render-vs-stored): the stored cwd is /work/proj; the rendered metadata shows
	// the displayCwd transform ("proj", the literal "/work/" prefix stripped) and does NOT carry the
	// absolute /work/proj — proving the transform ran, not a relative stored value. The entry's
	// STORED cwd field stays absolute (display-only; the filter/launch keep the canonical form).
	if strings.Contains(meta, "/work/proj") {
		t.Errorf("metadata line %q must NOT carry the absolute /work/proj (displayCwd must strip /work/)", meta)
	}
	if entries[0].cwd != testPwd {
		t.Errorf("stored cwd = %q, want the absolute %q (display is non-destructive)", entries[0].cwd, testPwd)
	}

	// An unselected row (a, lines[3] after b's two lines + the blank separator) indents under the
	// chevron and carries no chevron rune.
	unselected := lines[3]
	if strings.Contains(unselected, strings.TrimSpace(chevron)) {
		t.Errorf("unselected title line %q must NOT carry the chevron rune", unselected)
	}
	if !strings.HasPrefix(unselected, chevronBlank) {
		t.Errorf("unselected title line %q must indent by the chevron width", unselected)
	}
}

// TS-04-09: a synthetic row renders as a single bold line with no metadata line.
func TestSessionFrameSyntheticSingleLine(t *testing.T) {
	defer lipgloss.SetColorProfile(lipgloss.ColorProfile())
	lipgloss.SetColorProfile(termenv.TrueColor)

	m := appWith(buildEntries(contracts.SessionListResponse{}, "", nil)) // [Exit, Start new]
	lines := strings.Split(m.View(), "\n")

	// The Exit row, a blank separator, the Start row, the Ctrl+A footer => 4 lines. No pads.
	if len(lines) != 4 {
		t.Fatalf("synthetic frame lines = %d (%q), want 4 (two single-line rows + a blank separator + the footer)", len(lines), lines)
	}
	if !strings.Contains(lines[0], exitLabel) {
		t.Errorf("line 0 = %q, want the Exit row as the frame's first line", lines[0])
	}
	if lines[1] != "" {
		t.Errorf("line 1 = %q, want a blank separator", lines[1])
	}
	if !strings.Contains(lines[2], startNewLabel) {
		t.Errorf("line 2 = %q, want the Start row", lines[2])
	}
	if !strings.Contains(lines[3], "ctrl+a") {
		t.Errorf("line 3 = %q, want the Ctrl+A toggle footer", lines[3])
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

// TS-04-10: when the rows exceed the viewport height, scroll indicators appear and the windowed
// slice keeps the selected row visible.
func TestSessionFrameScrollIndicatorsOnOverflow(t *testing.T) {
	var views []contracts.SessionView
	for i := 0; i < 8; i++ {
		views = append(views, contracts.SessionView{
			Name: string(rune('a' + i)), Cwd: testPwd,
			LastActivityAt: fixedNow.Add(-time.Duration(i) * time.Hour),
		})
	}
	entries := buildEntries(contracts.SessionListResponse{Sessions: views}, testPwd, nil)
	m := appWith(entries)
	m.height = 8 // small viewport -> overflow

	// Cursor near the bottom: drive down several times.
	m = drive(m, "down", "down", "down", "down", "down", "down")
	out := m.View()
	if !strings.Contains(out, "↓") && !strings.Contains(out, "↑") {
		t.Errorf("frame %q must carry a scroll indicator on overflow", out)
	}
	// The selected row's title must be within the rendered window.
	sel := entries[m.sessions.cursor].title()
	if !strings.Contains(out, sel) {
		t.Errorf("frame must show the selected row %q; got %q", sel, out)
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

// TS-11-01: the session view's default is cwd-scoped (lists only the calling cwd's session).
func TestSessionViewDefaultCwdScoped(t *testing.T) {
	m := appOn(twoDirSessions(), "/work/a", nil)
	// entries: [in-a, Start new] — the /work/b session is NOT listed by default.
	got := labelsOf(m.sessions.entries)
	for _, l := range got {
		if l == "in-b" {
			t.Errorf("default view listed the cross-folder session %q; want cwd-scoped only %v", l, got)
		}
	}
	if len(m.sessions.entries) != 2 || m.sessions.entries[0].label != "in-a" {
		t.Errorf("entries = %v, want [in-a, Start new] (cwd-scoped, D082)", got)
	}
}

// TS-11-02: Ctrl+A expands the row list to BOTH folders' running sessions.
func TestSessionViewCtrlAExpandsAllFolders(t *testing.T) {
	expanded := drive(appOn(twoDirSessions(), "/work/a", nil), "ctrl+a")
	if !expanded.sessions.allFolders {
		t.Error("allFolders = false after Ctrl+A, want true")
	}
	got := labelsOf(expanded.sessions.entries)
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

// TS-11-03: after Ctrl+A, selecting a cross-folder (/work/b) session routes to OpenExisting(name)
// (opening in that session's OWN cwd from the registry, not Pwd).
func TestSessionViewCrossFolderOpensOwnCwd(t *testing.T) {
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

// The footer surfaces the Ctrl+A toggle and reflects its current state (cwd-scoped advertises "all
// folders"; expanded advertises "this folder only").
func TestSessionViewFooterReflectsToggleState(t *testing.T) {
	m := appOn(twoDirSessions(), "/work/a", nil)
	if !strings.Contains(m.View(), "ctrl+a · all folders") {
		t.Errorf("cwd-scoped footer = %q, want it to advertise `ctrl+a · all folders`", m.View())
	}
	expanded := drive(m, "ctrl+a")
	if !strings.Contains(expanded.View(), "ctrl+a · this folder only") {
		t.Errorf("expanded footer = %q, want it to advertise `ctrl+a · this folder only`", expanded.View())
	}
}

// TS-11-04: Ctrl+A twice toggles back to the cwd-scoped view.
func TestSessionViewCtrlAToggleBack(t *testing.T) {
	back := drive(appOn(twoDirSessions(), "/work/a", nil), "ctrl+a", "ctrl+a")
	if back.sessions.allFolders {
		t.Error("allFolders = true after two Ctrl+A presses, want false (toggled back)")
	}
	got := labelsOf(back.sessions.entries)
	for _, l := range got {
		if l == "in-b" {
			t.Errorf("after toggling back the view listed the cross-folder session %q; want cwd-scoped %v", l, got)
		}
	}
}

// CT-29: the two views' deliberate STATE asymmetry survives the rework. A STOPPED in-cwd session is
// listed by the cwd-scoped view (D082 — all states) and is NOT listed by the Ctrl+A all-folders view
// (running-only: a cross-folder reconnect only makes sense for a live session). Collapsing the two
// builders into one unfiltered view would let this row be picked here and routed into an open
// against dead tmux.
func TestSessionViewStateAsymmetryAcrossCtrlA(t *testing.T) {
	at := time.Now()
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		stoppedView("dead-in-a", "/work/a", at),
		runningView("live-in-b", "/work/b", at.Add(-time.Hour)),
	}}
	m := appOn(resp, "/work/a", nil)

	// The cwd-scoped view lists the STOPPED session (D082).
	if got := labelsOf(m.sessions.entries); !contains(got, "dead-in-a") {
		t.Errorf("cwd view = %v, want the STOPPED in-cwd session dead-in-a listed (D082: all states)", got)
	}

	expanded := drive(m, "ctrl+a")
	got := labelsOf(expanded.sessions.entries)
	if contains(got, "dead-in-a") {
		t.Errorf("all-folders view = %v, must NOT list the STOPPED session dead-in-a (running-only: a cross-folder reconnect only makes sense for a live session)", got)
	}
	if !contains(got, "live-in-b") {
		t.Errorf("all-folders view = %v, want the RUNNING cross-folder session live-in-b listed", got)
	}
}

// contains reports whether the label list holds name.
func contains(labels []string, name string) bool {
	for _, l := range labels {
		if l == name {
			return true
		}
	}
	return false
}

// TS-04-12: two View() calls on the same state return independent full frames (the in-place redraw
// invariant — the model never emits cumulative history).
func TestViewIndependentFrames(t *testing.T) {
	m := appWith(buildEntries(twoSessions(), testPwd, nil))
	first := m.View()
	second := m.View()
	if first != second {
		t.Errorf("two renders of the same state must be identical full frames:\n%q\n%q", first, second)
	}
}

// TS-04-12: drive the program through the REAL Bubble Tea event loop (teatest) headlessly — down then
// enter — and assert it finishes with the expected outcome and that the renderer emitted the rows.
// The teatest harness builds its own program with the standard in-place renderer, so this proves the
// model integrates with a real program runner; alt-screen entry and the restored scrollback are a
// program option and are operator-verified live (LV-01), never asserted here.
func TestSessionProgramTeatest(t *testing.T) {
	m := appWith(buildEntries(twoSessions(), testPwd, nil)) // [b, a, Start new]
	tm := teatest.NewTestModel(t, m, teatest.WithInitialTermSize(80, 24))

	tm.Send(tea.KeyMsg{Type: tea.KeyDown})
	tm.Send(tea.KeyMsg{Type: tea.KeyEnter})

	final := tm.FinalModel(t, teatest.WithFinalTimeout(3*time.Second))
	app := final.(sessionApp)
	if app.outcome.kind != outcomeOpen || app.outcome.name != "a" {
		t.Fatalf("final outcome = %+v, want an open of session a (down then enter)", app.outcome)
	}

	out, err := io.ReadAll(tm.FinalOutput(t, teatest.WithFinalTimeout(3*time.Second)))
	if err != nil {
		t.Fatalf("read final output: %v", err)
	}
	if !strings.Contains(string(out), "b") || !strings.Contains(string(out), "a") {
		t.Errorf("program output must have rendered the session titles; got %q", out)
	}
}

// TS-01-05 (WK-01): buildEntries / buildAllFolderEntries exclude an already-attached name while the
// non-attached names survive (the unit-level filter proof, independent of the view).
func TestBuildersFilterAttachedNames(t *testing.T) {
	attached := map[string]bool{"b": true}
	// cwd view: b hidden -> [a, Start new].
	entries := buildEntries(twoSessions(), testPwd, attached)
	if got := labelsOf(entries); len(entries) != 2 || entries[0].label != "a" || entries[1].label != startNewLabel {
		t.Fatalf("buildEntries = %v, want [a, Start new] (attached b filtered)", got)
	}
	// all-folders view: b hidden, a survives.
	got := labelsOf(buildAllFolderEntries(twoSessions(), attached))
	if contains(got, "b") {
		t.Errorf("buildAllFolderEntries = %v, must NOT list the attached session b", got)
	}
	if !contains(got, "a") {
		t.Errorf("buildAllFolderEntries = %v, want the non-attached a present", got)
	}
}

// TS-01-03 (WK-01): a session hidden in the cwd view because it is attached stays hidden after Ctrl+A
// expands to the all-folders view (the toggle rebuild re-applies the held attached set).
func TestSessionViewCtrlAKeepsAttachedFilter(t *testing.T) {
	at := time.Now()
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "in-a", State: contracts.SessionStateRunning, Cwd: "/work/a", LastActivityAt: at},
		{Name: "in-b", State: contracts.SessionStateRunning, Cwd: "/work/b", LastActivityAt: at.Add(-time.Hour)},
	}}
	m := appOn(resp, "/work/a", map[string]bool{"in-a": true})
	// cwd view: in-a is attached -> hidden (the cwd list is empty -> Exit/Start new fallback).
	if contains(labelsOf(m.sessions.entries), "in-a") {
		t.Fatalf("cwd view listed the attached session in-a: %v", labelsOf(m.sessions.entries))
	}

	got := labelsOf(drive(m, "ctrl+a").sessions.entries)
	if contains(got, "in-a") {
		t.Errorf("all-folders view reintroduced the attached session in-a: %v", got)
	}
	if !contains(got, "in-b") {
		t.Errorf("all-folders view = %v, want the non-attached cross-folder in-b present", got)
	}
}

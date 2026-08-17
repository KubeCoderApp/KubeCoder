package sessioncli

import (
	"fmt"
	"io"
	"regexp"
	"strconv"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/exp/teatest/v2"
)

// --- harness ---

// pressTab feeds ONE key and returns the resulting model together with the command it issued, so a
// test can tell "the key was ignored" (a nil command, the model unchanged) from "the key ended the
// program" (a tea.Quit).
func pressTab(m tabApp, key string) (tabApp, tea.Cmd) {
	next, cmd := m.Update(keyMsg(key))
	return next.(tabApp), cmd
}

// driveTab feeds the scripted keys into the program and stops at the first quit. The program issues
// no command but tea.Quit, so there is nothing else to pump.
func driveTab(m tabApp, keys ...string) tabApp {
	cur := tea.Model(m)
	for _, k := range keys {
		next, cmd := cur.Update(keyMsg(k))
		cur = next
		if cmd != nil {
			if _, quit := cmd().(tea.QuitMsg); quit {
				break
			}
		}
	}
	return cur.(tabApp)
}

// ansi strips the SGR escape sequences Lipgloss wraps styled text in, so a test can assert on the
// TEXT of a line independently of the styling around it.
var ansi = regexp.MustCompile(`\x1b\[[0-9;]*m`)

func plain(s string) string { return ansi.ReplaceAllString(s, "") }

// plainLines splits a frame into its lines with the styling stripped.
func plainLines(frame string) []string {
	out := strings.Split(frame, "\n")
	for i, l := range out {
		out[i] = plain(l)
	}
	return out
}

// tabFolderRows seeds n launch-folder rows whose display label and launch cwd differ, so a test can
// tell which of the two an outcome carried.
func tabFolderRows(n int) []folderEntry {
	rows := make([]folderEntry, 0, n)
	for i := 0; i < n; i++ {
		rows = append(rows, folderEntry{
			display:   fmt.Sprintf("folder%02d", i),
			launchCwd: fmt.Sprintf("Cand%02d", i),
		})
	}
	return rows
}

// tabSessionRows seeds n Reconnect rows, each an hour older than the last relative to fixedNow, with
// a display title distinct from the tmux name so a test can tell which one an open carried.
func tabSessionRows(n int) []sessionRow {
	rows := make([]sessionRow, 0, n)
	for i := 0; i < n; i++ {
		rows = append(rows, sessionRow{
			title:          fmt.Sprintf("session%02d", i),
			cwd:            fmt.Sprintf("/work/proj%02d", i),
			lastActivityAt: fixedNow.Add(-time.Duration(i+1) * time.Hour),
			name:           fmt.Sprintf("claude-%02d", i),
		})
	}
	return rows
}

// tabAppWith builds the program over the given rows, opening on tab, with the humanizer pinned to
// fixedNow.
func tabAppWith(folders []folderEntry, sessions []sessionRow, tab tabKind) tabApp {
	return newTabApp(tabAppInput{folders: folders, sessions: sessions, tab: tab, now: fixedNow})
}

// bothTabs pairs each tab with the reader of its OWN cursor, so a binding that must behave identically
// on the cwd selector (New) and the session selector (Reconnect) is asserted once over both.
var bothTabs = []struct {
	name   string
	tab    tabKind
	cursor func(tabApp) int
}{
	{"New", tabNew, func(m tabApp) int { return m.folderCursor }},
	{"Reconnect", tabReconnect, func(m tabApp) int { return m.sessionCursor }},
}

// --- keys: tabs, cursors, choosing, closing ---

// The left/right arrows switch tabs and CLAMP at both ends of the tab list (Left on the leftmost tab
// and Right on the rightmost stay put rather than wrapping around).
func TestTabSwitchingClampsAtBothEnds(t *testing.T) {
	m := tabAppWith(tabFolderRows(3), tabSessionRows(3), tabNew)

	if got := driveTab(m, "right").tab; got != tabReconnect {
		t.Errorf("tab after right = %v, want the Reconnect tab", got)
	}
	if got := driveTab(m, "right", "left").tab; got != tabNew {
		t.Errorf("tab after right,left = %v, want back on New", got)
	}
	// Left on the leftmost tab and Right on the rightmost do not wrap.
	if got := driveTab(m, "left").tab; got != tabNew {
		t.Errorf("tab after left from New = %v, want New (clamped, no wrap)", got)
	}
	if got := driveTab(m, "right", "right", "right").tab; got != tabReconnect {
		t.Errorf("tab after three rights = %v, want Reconnect (clamped, no wrap)", got)
	}
}

// Each tab owns its own cursor: moving on one tab, switching away and coming back must leave the
// other tab's highlight exactly where it was.
func TestTabCursorsAreIndependent(t *testing.T) {
	m := driveTab(tabAppWith(tabFolderRows(5), tabSessionRows(5), tabNew),
		"down", "down", // New -> row 2
		"right",         // Reconnect
		"down",          // Reconnect -> row 1
		"left", "right", // away and back
	)

	if m.folderCursor != 2 {
		t.Errorf("New cursor = %d, want 2 (untouched by the moves on the other tab)", m.folderCursor)
	}
	if m.sessionCursor != 1 {
		t.Errorf("Reconnect cursor = %d, want 1 (untouched by leaving and returning)", m.sessionCursor)
	}
}

// Home jumps the selected tab's cursor to the FIRST row and End to the LAST, on both tabs, and
// pressing either again stays put rather than walking off the end (R2).
func TestTabHomeAndEndJumpToTheEndsOfTheList(t *testing.T) {
	for _, tc := range bothTabs {
		m := tabAppWith(tabFolderRows(5), tabSessionRows(5), tc.tab)
		for _, step := range []struct {
			keys []string
			want int
		}{
			{[]string{"down", "down", "end"}, 4},
			{[]string{"end", "home"}, 0},
			{[]string{"end", "end"}, 4},
			{[]string{"home", "home"}, 0},
			{[]string{"down", "home"}, 0},
		} {
			if got := tc.cursor(driveTab(m, step.keys...)); got != step.want {
				t.Errorf("%s tab: cursor after %v = %d, want row %d", tc.name, step.keys, got, step.want)
			}
		}
	}
}

// Home and End move the SELECTED tab's cursor only — the other tab's highlight stays where the
// operator left it, exactly as the arrows leave it.
func TestTabHomeAndEndMoveOnlyTheSelectedTabsCursor(t *testing.T) {
	m := driveTab(tabAppWith(tabFolderRows(5), tabSessionRows(5), tabNew),
		"right", "down", "down", // Reconnect -> row 2
		"left", "end", // back on New -> its last row
	)
	if m.folderCursor != 4 {
		t.Errorf("New cursor after End = %d, want the last row 4", m.folderCursor)
	}
	if m.sessionCursor != 2 {
		t.Errorf("Reconnect cursor = %d, want 2 (untouched by End on the other tab)", m.sessionCursor)
	}
}

// On an EMPTY list Home and End do nothing — one rule with the arrows, which clamp to 0 there — and
// neither ends the program.
func TestTabHomeAndEndAreInertOnAnEmptyList(t *testing.T) {
	for _, tc := range []struct {
		name string
		m    tabApp
	}{
		{"New with no folders", tabAppWith(nil, tabSessionRows(3), tabNew)},
		{"Reconnect with no sessions", tabAppWith(tabFolderRows(3), nil, tabReconnect)},
	} {
		for _, key := range []string{"home", "end"} {
			after, cmd := pressTab(tc.m, key)
			if after.folderCursor != tc.m.folderCursor || after.sessionCursor != tc.m.sessionCursor {
				t.Errorf("%s: %s moved a cursor (folder=%d session=%d), want both left where they were",
					tc.name, key, after.folderCursor, after.sessionCursor)
			}
			if cmd != nil {
				t.Errorf("%s: %s issued a command, want it inert (it must not end the program)", tc.name, key)
			}
		}
	}
}

// Enter on the New tab creates in the highlighted folder's LAUNCH CWD (not its display label);
// Enter on the Reconnect tab opens the highlighted session by its TMUX NAME (not its title).
func TestTabEnterChoosesPerTab(t *testing.T) {
	created := driveTab(tabAppWith(tabFolderRows(3), tabSessionRows(3), tabNew), "down", "enter")
	if created.outcome.kind != outcomeCreate || created.outcome.cwd != "Cand01" {
		t.Errorf("outcome = %+v, want a create in the highlighted folder's launch cwd Cand01", created.outcome)
	}
	if created.outcome.name != "" {
		t.Errorf("create outcome names session %q, want none", created.outcome.name)
	}

	opened := driveTab(tabAppWith(tabFolderRows(3), tabSessionRows(3), tabReconnect), "down", "down", "enter")
	if opened.outcome.kind != outcomeOpen || opened.outcome.name != "claude-02" {
		t.Errorf("outcome = %+v, want an open of the highlighted session claude-02", opened.outcome)
	}
	if opened.outcome.cwd != "" {
		t.Errorf("open outcome carries cwd %q, want none — only a create carries a cwd to start in", opened.outcome.cwd)
	}
}

// Esc and Ctrl+C close the whole program from EITHER tab, having started and opened nothing. The
// outcome carries neither a cwd nor a name, so a close can never reach a Start or an open.
func TestTabEscAndCtrlCCloseFromEitherTab(t *testing.T) {
	for _, tab := range []tabKind{tabNew, tabReconnect} {
		for _, key := range []string{"esc", "ctrl+c"} {
			m := driveTab(tabAppWith(tabFolderRows(3), tabSessionRows(3), tab), key)
			if m.outcome.kind != outcomeCancel {
				t.Errorf("tab %v, %s: outcome = %+v, want the closing outcome", tab, key, m.outcome)
			}
			if m.outcome.cwd != "" || m.outcome.name != "" {
				t.Errorf("tab %v, %s: outcome = %+v, want nothing to start and nothing to open", tab, key, m.outcome)
			}
		}
	}
}

// Ctrl+A is inert on both tabs — the scoping toggle it drove on the surface this replaces is gone,
// and the key must not move a cursor, switch a tab or end the program.
func TestTabCtrlAIsInert(t *testing.T) {
	for _, tab := range []tabKind{tabNew, tabReconnect} {
		before := tabAppWith(tabFolderRows(3), tabSessionRows(3), tab)
		after, cmd := pressTab(before, "ctrl+a")
		if after.tab != before.tab || after.folderCursor != before.folderCursor || after.sessionCursor != before.sessionCursor {
			t.Errorf("tab %v: Ctrl+A changed the model (tab=%v folder=%d session=%d), want it ignored",
				tab, after.tab, after.folderCursor, after.sessionCursor)
		}
		if cmd != nil {
			t.Errorf("tab %v: Ctrl+A issued a command, want the key ignored (it must not end the program)", tab)
		}
	}
}

// The warning a caller raised BEFORE the program started rides out with whatever the operator
// decided, so it is printed on a restored terminal rather than into the live frame.
func TestTabWarningRidesOutWithEveryOutcome(t *testing.T) {
	const warning = "warning: could not fetch launch-folder candidates: boom"
	build := func(tab tabKind) tabApp {
		return newTabApp(tabAppInput{
			folders:  tabFolderRows(2),
			sessions: tabSessionRows(2),
			tab:      tab,
			now:      fixedNow,
			warning:  warning,
		})
	}
	for _, tc := range []struct {
		name string
		m    tabApp
	}{
		{"create", driveTab(build(tabNew), "enter")},
		{"open", driveTab(build(tabReconnect), "enter")},
		{"close", driveTab(build(tabNew), "esc")},
	} {
		if tc.m.outcome.warning != warning {
			t.Errorf("%s outcome.warning = %q, want the pre-program warning carried out", tc.name, tc.m.outcome.warning)
		}
	}
}

// --- the mouse: the reporting mode, and the wheel ---

// wheelMsg builds the wheel message a terminal sends for one scroll notch at (x, y). The button is the
// whole of what the model reads; the coordinates are here so a test can prove the wheel is not
// hit-tested.
func wheelMsg(button tea.MouseButton, x, y int) tea.MouseWheelMsg {
	return tea.MouseWheelMsg{Button: button, X: x, Y: y}
}

// scrollTab feeds n wheel notches of one button at the frame's top-left corner, failing if any of them
// issued a command: the wheel moves the cursor and does nothing else, so it can neither decide an
// outcome nor end the program.
func scrollTab(t *testing.T, m tabApp, button tea.MouseButton, n int) tabApp {
	t.Helper()
	for i := 0; i < n; i++ {
		next, cmd := m.Update(wheelMsg(button, 0, 0))
		if cmd != nil {
			t.Fatalf("wheel notch %d issued a command, want the wheel to move the cursor and nothing else", i+1)
		}
		m = next.(tabApp)
	}
	return m
}

// The wheel moves the selected tab's cursor, one row per notch, up or down — and clamps at both ends
// exactly as the arrows clamp.
func TestTabWheelMovesTheCursorOneRowPerNotch(t *testing.T) {
	for _, tc := range bothTabs {
		m := tabAppWith(tabFolderRows(5), tabSessionRows(5), tc.tab)
		m.height = 24

		down3 := scrollTab(t, m, tea.MouseWheelDown, 3)
		if got := tc.cursor(down3); got != 3 {
			t.Errorf("%s tab: cursor after 3 notches down = %d, want row 3 (one row per notch)", tc.name, got)
		}
		if got := tc.cursor(scrollTab(t, down3, tea.MouseWheelUp, 1)); got != 2 {
			t.Errorf("%s tab: cursor after one notch back up = %d, want row 2", tc.name, got)
		}
		if got := tc.cursor(scrollTab(t, m, tea.MouseWheelUp, 3)); got != 0 {
			t.Errorf("%s tab: cursor after 3 notches up from the first row = %d, want row 0 (clamped)", tc.name, got)
		}
		if got := tc.cursor(scrollTab(t, m, tea.MouseWheelDown, 9)); got != 4 {
			t.Errorf("%s tab: cursor after 9 notches down over 5 rows = %d, want the last row 4 (clamped)", tc.name, got)
		}
	}
}

// The wheel moves the CURSOR, which is what the visible window is derived from — so scrolling a list
// taller than the viewport brings the scrolled-to row on screen and leaves the rows it passed behind.
// The cursor cannot end up outside the window it scrolled.
func TestTabWheelScrollsTheWindowWithTheCursor(t *testing.T) {
	m := tabAppWith(tabFolderRows(20), nil, tabNew)
	m.height = 14 // (14 - tabFrameFixedRows) / folderRowsPer = 7 visible rows
	bottom := scrollTab(t, m, tea.MouseWheelDown, 19)

	if bottom.folderCursor != 19 {
		t.Fatalf("cursor after 19 notches down over 20 rows = %d, want the last row 19", bottom.folderCursor)
	}
	frame := plain(bottom.View().Content)
	if !strings.Contains(frame, chevron+"folder19") {
		t.Errorf("frame = %q, want the scrolled-to row folder19 on screen carrying the chevron", frame)
	}
	if strings.Contains(frame, "folder00") {
		t.Errorf("frame = %q, want the rows scrolled past out of the window", frame)
	}
	if !strings.Contains(frame, "↑") || strings.Contains(frame, "↓") {
		t.Errorf("frame = %q, want the ↑ indicator alone — the wheel stopped on the last row", frame)
	}
}

// The wheel is NOT hit-tested: the picker owns the whole screen and has one row list on it, so a notch
// anywhere in the frame — over the tab bar, over the footer, or in a column far past the row's text —
// moves that list.
func TestTabWheelIsNotHitTested(t *testing.T) {
	m := tabAppWith(tabFolderRows(5), nil, tabNew)
	m.height = 24
	for _, at := range []struct {
		where string
		x, y  int
	}{
		{"the tab bar", 2, 1},
		{"the footer", 0, 23},
		{"a column far past the row text", 200, 3},
	} {
		next, cmd := m.Update(wheelMsg(tea.MouseWheelDown, at.x, at.y))
		if got := next.(tabApp).folderCursor; got != 1 {
			t.Errorf("a notch down over %s left the cursor at %d, want row 1", at.where, got)
		}
		if cmd != nil {
			t.Errorf("a notch down over %s issued a command, want the wheel to move the cursor only", at.where)
		}
	}
}

// Everything the reporting mode delivers that is neither a wheel notch, a LEFT press nor pointer
// motion is inert, exactly as every unbound key is: the horizontal wheel, the other buttons, and
// releases — the click acts on the press, so the release that follows one must carry nothing of its
// own. Y 4 is a row line on both tabs at this height, so each of these is delivered onto a target a
// left press WOULD have acted on.
func TestTabOtherMouseMessagesAreInert(t *testing.T) {
	for _, tab := range []tabKind{tabNew, tabReconnect} {
		before := tabAppWith(tabFolderRows(5), tabSessionRows(5), tab)
		before.height = 24
		for _, msg := range []tea.Msg{
			wheelMsg(tea.MouseWheelLeft, 2, 3),
			wheelMsg(tea.MouseWheelRight, 2, 3),
			tea.MouseClickMsg{Button: tea.MouseRight, X: 2, Y: 4},
			tea.MouseClickMsg{Button: tea.MouseMiddle, X: 2, Y: 4},
			tea.MouseReleaseMsg{Button: tea.MouseLeft, X: 2, Y: 4},
		} {
			next, cmd := before.Update(msg)
			after := next.(tabApp)
			if !sameSelection(after, before) {
				t.Errorf("tab %v: %s changed the model (tab=%v folder=%d session=%d hover=%v/%d outcome=%+v), want it ignored",
					tab, msg, after.tab, after.folderCursor, after.sessionCursor, after.hovering, after.hoverRow, after.outcome)
			}
			if cmd != nil {
				t.Errorf("tab %v: %s issued a command, want it ignored (it must not act or end the program)", tab, msg)
			}
		}
	}
}

// --- the mouse: hover and clicks ---

// clickTab feeds a LEFT press at (x, y) and returns the resulting model with the command it issued, so
// a test can tell a click that only moved the selection from one that decided and quit.
func clickTab(m tabApp, x, y int) (tabApp, tea.Cmd) {
	next, cmd := m.Update(tea.MouseClickMsg{Button: tea.MouseLeft, X: x, Y: y})
	return next.(tabApp), cmd
}

// hoverTab feeds bare pointer motion to (x, y), failing if it issued a command: motion moves the
// chevron and can never act.
func hoverTab(t *testing.T, m tabApp, x, y int) tabApp {
	t.Helper()
	next, cmd := m.Update(tea.MouseMotionMsg{X: x, Y: y})
	if cmd != nil {
		t.Fatalf("motion to (%d,%d) issued a command, want motion to move the chevron and nothing else", x, y)
	}
	return next.(tabApp)
}

// quits reports whether cmd is the tea.Quit a decision ends the program with.
func quits(cmd tea.Cmd) bool {
	if cmd == nil {
		return false
	}
	_, quit := cmd().(tea.QuitMsg)
	return quit
}

// sameSelection reports whether two models agree on everything a mouse message could move: the tab,
// both cursors, the pointer, the hover derived from it and the decision.
func sameSelection(a, b tabApp) bool {
	return a.tab == b.tab && a.folderCursor == b.folderCursor && a.sessionCursor == b.sessionCursor &&
		a.pointerX == b.pointerX && a.pointerY == b.pointerY &&
		a.hovering == b.hovering && a.hoverRow == b.hoverRow && a.outcome == b.outcome
}

// frameLineOf returns the index of the ONE frame line whose text carries want — a test addresses a
// line by what the operator sees on it rather than by arithmetic that mirrors the geometry it is
// checking.
func frameLineOf(t *testing.T, m tabApp, want string) int {
	t.Helper()
	found := -1
	for i, line := range plainLines(m.View().Content) {
		if strings.Contains(line, want) {
			if found >= 0 {
				t.Fatalf("%q is on frame lines %d and %d, want exactly one", want, found, i)
			}
			found = i
		}
	}
	if found < 0 {
		t.Fatalf("no frame line carries %q:\n%s", want, plain(m.View().Content))
	}
	return found
}

// rowTextRe reads the row index a frame line SHOWS out of its rendered text — folderNN on the New
// tab, sessionNN (the title line) or projNN (the metadata line's cwd) on Reconnect. A hit-test
// expectation derived this way comes from what is rendered rather than from the geometry under test.
var rowTextRe = regexp.MustCompile(`(?:folder|session|proj)(\d\d)`)

func rowOnLine(line string) (int, bool) {
	match := rowTextRe.FindStringSubmatch(line)
	if match == nil {
		return 0, false
	}
	i, _ := strconv.Atoi(match[1]) // two digits, matched by the pattern
	return i, true
}

// rowOfOutcome reads back which row a decision came from: the New tab's launch cwd is CandNN and the
// Reconnect tab's session name claude-NN, both seeded DISTINCT from the row's rendered text, so a
// click that resolved to the wrong row cannot pass.
func rowOfOutcome(o outcome) (int, bool) {
	var i int
	switch o.kind {
	case outcomeCreate:
		if _, err := fmt.Sscanf(o.cwd, "Cand%d", &i); err == nil {
			return i, true
		}
	case outcomeOpen:
		if _, err := fmt.Sscanf(o.name, "claude-%d", &i); err == nil {
			return i, true
		}
	}
	return 0, false
}

// A left click on a cwd-selector (New) row launches in THAT folder immediately — what Enter on it does
// — whether or not it was the highlighted row, and from anywhere on its line: the target is the whole
// line, edge to edge, not the columns the folder name occupies.
func TestTabClickOnANewRowCreatesInThatFolder(t *testing.T) {
	m := tabAppWith(tabFolderRows(5), tabSessionRows(5), tabNew)
	m.height = 24
	if m.folderCursor == 3 {
		t.Fatalf("the fixture highlights row 3, but this must click a row the keyboard has NOT selected")
	}
	y := frameLineOf(t, m, "folder03")

	for _, x := range []int{0, 1, 9, 60, 200} {
		after, cmd := clickTab(m, x, y)
		if after.outcome.kind != outcomeCreate || after.outcome.cwd != "Cand03" {
			t.Errorf("a click at column %d of the folder03 line decided %+v, want a create in that row's launch cwd Cand03", x, after.outcome)
		}
		if !quits(cmd) {
			t.Errorf("a click at column %d issued %v, want the program to quit on the decision, as Enter does", x, cmd)
		}
		if after.sessionCursor != m.sessionCursor {
			t.Errorf("a click at column %d moved the OTHER tab's cursor to %d", x, after.sessionCursor)
		}
	}
}

// A left click on a session-selector (Reconnect) row reconnects to THAT session immediately — what
// Enter on it does. Both of the row's lines are the row: its title and its metadata line alike.
func TestTabClickOnAReconnectRowOpensThatSession(t *testing.T) {
	m := tabAppWith(tabFolderRows(5), tabSessionRows(5), tabReconnect)
	m.height = 24
	title := frameLineOf(t, m, "session03")
	meta := frameLineOf(t, m, "proj03")
	if meta != title+1 {
		t.Fatalf("the metadata line of session03 is at %d and its title at %d, want them adjacent", meta, title)
	}

	for _, tc := range []struct {
		what string
		y    int
	}{{"title line", title}, {"metadata line", meta}} {
		for _, x := range []int{0, 4, 60, 200} {
			after, cmd := clickTab(m, x, tc.y)
			if after.outcome.kind != outcomeOpen || after.outcome.name != "claude-03" {
				t.Errorf("a click at column %d of session03's %s decided %+v, want an open of that row's session claude-03", x, tc.what, after.outcome)
			}
			if !quits(cmd) {
				t.Errorf("a click at column %d of session03's %s issued %v, want the program to quit on the decision", x, tc.what, cmd)
			}
		}
	}
}

// A left click on a tab's label cell selects that tab and decides nothing; the cursors stay where the
// operator left them. Only the cells' OWN columns select — the space joining them and everything past
// the last cell hit nothing — and clicking the tab already selected changes nothing.
func TestTabClickOnATabLabelSelectsThatTab(t *testing.T) {
	m := tabAppWith(tabFolderRows(3), tabSessionRows(3), tabNew)
	m.height = 24
	bar := frameLineOf(t, m, tabLabelReconnect)
	text := plainLines(m.View().Content)[bar]
	label := fmt.Sprintf("%s (%d)", tabLabelReconnect, 3)
	reconnect := strings.Index(text, label)

	switched, cmd := clickTab(m, reconnect, bar)
	if switched.tab != tabReconnect {
		t.Errorf("a click on the Reconnect label selected tab %v, want the Reconnect tab", switched.tab)
	}
	if cmd != nil || switched.outcome != (outcome{}) {
		t.Errorf("a click on a tab decided %+v issuing %v, want a tab switch and nothing else", switched.outcome, cmd)
	}
	if switched.folderCursor != m.folderCursor || switched.sessionCursor != m.sessionCursor {
		t.Errorf("a tab click moved a cursor (folder=%d session=%d), want both untouched", switched.folderCursor, switched.sessionCursor)
	}
	if same, cmd := clickTab(m, strings.Index(text, tabLabelNew), bar); !sameSelection(same, m) || cmd != nil {
		t.Errorf("a click on the ALREADY selected tab changed the model (tab=%v folder=%d), want nothing to happen", same.tab, same.folderCursor)
	}

	// The cells are ` New ` and ` Reconnect (3) ` joined by one space: the joining column and every
	// column past the bar select nothing.
	for _, x := range []int{reconnect - 2, len(text), len(text) + 40} {
		if after, cmd := clickTab(m, x, bar); !sameSelection(after, m) || cmd != nil {
			t.Errorf("a click at column %d of the tab bar selected tab %v, want a column outside both label cells to hit nothing", x, after.tab)
		}
	}
}

// A tab click resolves only while the bar is actually ON SCREEN. At the heights where the frame's
// leading-line drop bites, the tab bar is among the lines dropped — and a dropped line takes its hit
// target with it, so no click anywhere can then reach a tab.
func TestTabClickOnATabAtTheDropHeights(t *testing.T) {
	full := tabAppWith(tabFolderRows(3), tabSessionRows(3), tabNew)
	full.height = 24
	label := fmt.Sprintf("%s (%d)", tabLabelReconnect, 3)
	barText := plainLines(full.View().Content)[frameLineOf(t, full, tabLabelReconnect)]
	cell := strings.Index(barText, tabCell(label)) // the Reconnect cell's first column

	for height := 1; height <= 9; height++ {
		m := tabAppWith(tabFolderRows(3), tabSessionRows(3), tabNew)
		m.height = height
		onScreen := -1
		for i, line := range plainLines(m.View().Content) {
			if strings.Contains(line, tabLabelNew) && strings.Contains(line, tabLabelReconnect) {
				onScreen = i
			}
		}
		for y := 0; y < height; y++ {
			for x := 0; x < len(barText)+4; x++ {
				after, _ := clickTab(m, x, y)
				want := y == onScreen && x >= cell && x < cell+len(tabCell(label))
				if got := after.tab == tabReconnect; got != want {
					t.Errorf("height %d: a click at (%d,%d) selected Reconnect = %v, want %v (the bar is on line %d)",
						height, x, y, got, want, onScreen)
				}
			}
		}
	}
}

// The chevron moves onto the HOVERED row and renders in that row's own text colour; the bold-accent
// keyboard highlight does not move. Titles stay in column whichever row carries the chevron, and only
// one row carries it.
func TestTabHoverMovesTheChevronAndNotTheHighlight(t *testing.T) {
	m := tabAppWith(tabFolderRows(5), nil, tabNew)
	m.height = 24
	hovered := hoverTab(t, m, 60, frameLineOf(t, m, "folder03")) // a column far past the row's 8-cell name

	frame := hovered.View().Content
	if want := m.styles.unselectedTitle.Render(chevron + "folder03"); !strings.Contains(frame, want) {
		t.Errorf("frame = %q, want the hovered row's chevron rendered in the line's own text colour (%q)", frame, want)
	}
	if want := chevronBlank + m.styles.selectedTitle.Render("folder00"); !strings.Contains(frame, want) {
		t.Errorf("frame = %q, want the cursor row to keep its accent highlight and lose the chevron (%q)", frame, want)
	}
	if hovered.folderCursor != m.folderCursor {
		t.Errorf("hovering moved the cursor to %d, want the keyboard selection left alone", hovered.folderCursor)
	}
	if got := strings.Count(plain(frame), strings.TrimSpace(chevron)); got != 1 {
		t.Errorf("frame = %q carries %d chevrons, want exactly one", plain(frame), got)
	}
	for i := 0; i < 5; i++ {
		name := fmt.Sprintf("folder%02d", i)
		line := plainLines(frame)[frameLineOf(t, hovered, name)]
		if line != chevron+name && line != chevronBlank+name {
			t.Errorf("row line %q, want %q or %q — the titles stay in column whichever row carries the chevron", line, chevron+name, chevronBlank+name)
		}
	}

	// The chevron on the cursor row takes the ACCENT, which is exactly today's rendering.
	onCursor := hoverTab(t, m, 0, frameLineOf(t, m, "folder00"))
	if want := m.styles.selectedTitle.Render(chevron + "folder00"); !strings.Contains(onCursor.View().Content, want) {
		t.Errorf("frame = %q, want the accent chevron when the hovered row IS the cursor row (%q)", onCursor.View().Content, want)
	}
	if got, want := onCursor.View().Content, m.View().Content; got != want {
		t.Errorf("hovering the cursor row rendered %q, want the frame it already had %q", got, want)
	}

	// A session row's metadata line is that row too, and its chevron lands on the row's title line.
	rec := tabAppWith(nil, tabSessionRows(5), tabReconnect)
	rec.height = 24
	viaMeta := hoverTab(t, rec, 0, frameLineOf(t, rec, "proj03"))
	if want := rec.styles.unselectedTitle.Render(chevron + "session03"); !strings.Contains(viaMeta.View().Content, want) {
		t.Errorf("frame = %q, want hovering the metadata line to chevron its own row's title (%q)", viaMeta.View().Content, want)
	}
}

// Motion onto anything that is not a row clears the hover, which returns the chevron to the cursor row
// and restores exactly the frame the picker rendered before any pointer arrived.
func TestTabHoverOffTheRowsRestoresTheCursorChevron(t *testing.T) {
	m := tabAppWith(tabFolderRows(5), nil, tabNew)
	m.height = 24
	onRow := hoverTab(t, m, 0, frameLineOf(t, m, "folder03"))

	for _, at := range []struct {
		where string
		x, y  int
	}{
		{"the tab bar", 2, 1},
		{"the blank line under it", 0, 2},
		{"the filler", 0, 20},
		{"the footer", 0, 23},
		{"below the frame", 0, 99},
	} {
		cleared := hoverTab(t, onRow, at.x, at.y)
		if cleared.hovering {
			t.Errorf("motion onto %s left the hover on row %d, want it cleared", at.where, cleared.hoverRow)
		}
		if got, want := cleared.View().Content, m.View().Content; got != want {
			t.Errorf("motion onto %s rendered %q, want the un-hovered frame %q", at.where, got, want)
		}
	}

	// The New tab's empty state stands where rows would be without being one.
	empty := tabAppWith(nil, tabSessionRows(2), tabNew)
	empty.height = 20
	if h := hoverTab(t, empty, 0, frameLineOf(t, empty, folderEmptyMessage)); h.hovering {
		t.Errorf("the %q line took the hover, want it inert like every other non-row line", folderEmptyMessage)
	}
}

// chevronAgreesWithTheClick fails unless the ONE chevron in m's frame marks exactly the row a left
// press at (x, y) would activate — the cursor row when a press there activates nothing, which is the
// picker's no-hover rendering. It reads the marked row out of the RENDERED line rather than out of the
// model, so an expectation cannot be derived from the geometry it is checking.
func chevronAgreesWithTheClick(t *testing.T, m tabApp, x, y int, what string) {
	t.Helper()
	clicked, _ := clickTab(m, x, y)
	want, activated := rowOfOutcome(clicked.outcome)
	if !activated {
		want = m.cursor()
	}

	lines := plainLines(m.View().Content)
	marked := -1
	for i, line := range lines {
		if !strings.Contains(line, strings.TrimSpace(chevron)) {
			continue
		}
		if marked >= 0 {
			t.Fatalf("%s: the frame carries a chevron on lines %d and %d, want exactly one:\n%s", what, marked, i, strings.Join(lines, "\n"))
		}
		marked = i
	}
	if marked < 0 {
		t.Fatalf("%s: the frame carries no chevron at all:\n%s", what, strings.Join(lines, "\n"))
	}
	if got, isRow := rowOnLine(lines[marked]); !isRow || got != want {
		t.Errorf("%s: the chevron is on %q but a press at (%d,%d) acts on row %d:\n%s",
			what, lines[marked], x, y, want, strings.Join(lines, "\n"))
	}
}

// The chevron names the row a click would activate, and it goes on naming it when the frame re-lays
// under a MOTIONLESS pointer. A cursor move re-windows the row block, a tab switch replaces it, and
// none of the keyboard, Home/End or the wheel moves the pointer — so the hover is RE-RESOLVED against
// the new frame rather than remembered or dropped. Remembering it would mark a row the pointer had
// left; dropping it would return the chevron to the cursor row while a press at the unmoved pointer
// still acts on the row under it. Asserted at every line of the frame, on both tabs, over a list that
// fits the viewport (where the row block does not move at all) and one that scrolls through the
// pointer.
func TestTabHoverFollowsTheFrameUnderAMotionlessPointer(t *testing.T) {
	const x = 0
	for _, tc := range bothTabs {
		for _, fixture := range []struct {
			what   string
			rows   int
			height int
		}{
			{"a list that fits the viewport", 5, 40},
			{"a list that scrolls under the pointer", 30, 14},
		} {
			m := tabAppWith(tabFolderRows(fixture.rows), tabSessionRows(fixture.rows), tc.tab)
			m.height = fixture.height

			for y := range plainLines(m.View().Content) {
				hovered := hoverTab(t, m, x, y)
				for _, ev := range []struct {
					what string
					next tabApp
				}{
					{"a down arrow", driveTab(hovered, "down")},
					{"End", driveTab(hovered, "end")},
					{"a wheel notch", scrollTab(t, hovered, tea.MouseWheelDown, 1)},
					{"a left tab switch", driveTab(hovered, "left")},
					{"a right tab switch", driveTab(hovered, "right")},
				} {
					chevronAgreesWithTheClick(t, ev.next, x, y,
						fmt.Sprintf("%s tab, %s: hovering line %d then %s", tc.name, fixture.what, y, ev.what))
				}
			}
		}
	}
}

// Hover and click run the SAME hit test: at every position in the frame, motion marks a row exactly
// when a press there would activate one, and it marks the row that press would activate. The chevron
// can therefore never point at a row a click would miss.
func TestTabHoverAndClickResolveTheSameRow(t *testing.T) {
	for _, tc := range bothTabs {
		m := tabAppWith(tabFolderRows(30), tabSessionRows(30), tc.tab)
		m.height = 16
		m.folderCursor, m.sessionCursor = 15, 15

		for y := 0; y < m.height; y++ {
			for _, x := range []int{0, 3, 79} {
				hovered := hoverTab(t, m, x, y)
				clicked, _ := clickTab(m, x, y)
				row, activated := rowOfOutcome(clicked.outcome)
				if hovered.hovering != activated {
					t.Errorf("%s tab at (%d,%d): hover marks a row = %v but the click activated one = %v",
						tc.name, x, y, hovered.hovering, activated)
				}
				if activated && hovered.hoverRow != row {
					t.Errorf("%s tab at (%d,%d): hover marks row %d but the click activated row %d",
						tc.name, x, y, hovered.hoverRow, row)
				}
			}
		}
	}
}

// The row a click activates is the row whose text is on the line under the pointer — at every viewport
// height, including the ones where each scroll indicator appears and shifts the row block, where a
// session row's two lines and the separator that belongs to neither interleave, and where the frame's
// leading-line drop leaves no row block at all. A line showing no row activates nothing.
func TestTabClickResolvesToTheRowTheFrameShows(t *testing.T) {
	for _, tc := range bothTabs {
		for height := 1; height <= 40; height++ {
			m := tabAppWith(tabFolderRows(30), tabSessionRows(30), tc.tab)
			m.height = height
			m.folderCursor, m.sessionCursor = 15, 15
			lines := plainLines(m.View().Content)

			for y, line := range lines {
				want, isRow := rowOnLine(line)
				onTabBar := strings.Contains(line, tabLabelNew) && strings.Contains(line, tabLabelReconnect)
				for _, x := range []int{0, 79} {
					after, cmd := clickTab(m, x, y)
					switch {
					case isRow:
						got, activated := rowOfOutcome(after.outcome)
						if !activated || got != want {
							t.Errorf("%s tab at height %d: a click at (%d,%d) on %q decided %+v, want row %d",
								tc.name, height, x, y, line, after.outcome, want)
						}
						if !quits(cmd) {
							t.Errorf("%s tab at height %d: a click at (%d,%d) on %q issued %v, want the program to quit",
								tc.name, height, x, y, line, cmd)
						}
					case onTabBar:
						if after.outcome != (outcome{}) || cmd != nil {
							t.Errorf("%s tab at height %d: a click at (%d,%d) on the tab bar decided %+v, want a tab switch at most",
								tc.name, height, x, y, after.outcome)
						}
					default:
						if !sameSelection(after, m) || cmd != nil {
							t.Errorf("%s tab at height %d: a click at (%d,%d) on %q changed the model (tab=%v folder=%d session=%d outcome=%+v), want the line inert",
								tc.name, height, x, y, line, after.tab, after.folderCursor, after.sessionCursor, after.outcome)
						}
					}
				}
			}
		}
	}
}

// The lines that are chrome rather than content stay inert under a click, exactly as every unbound key
// is: the blank lines, both scroll indicators, the filler and the footer.
func TestTabClickOnTheChromeDoesNothing(t *testing.T) {
	m := tabAppWith(tabFolderRows(30), nil, tabNew)
	m.height = 14
	m.folderCursor = 15

	for _, at := range []struct {
		where string
		y     int
	}{
		{"the blank line above the tab bar", 0},
		{"the blank line under it", 2},
		{"the ↑ scroll indicator", frameLineOf(t, m, "↑")},
		{"the ↓ scroll indicator", frameLineOf(t, m, "↓")},
		{"the filler", m.height - 2},
		{"the footer", frameLineOf(t, m, tabFooter)},
	} {
		for _, x := range []int{0, 2, 40} {
			after, cmd := clickTab(m, x, at.y)
			if !sameSelection(after, m) || cmd != nil {
				t.Errorf("a click at column %d of %s changed the model (folder=%d outcome=%+v), want it inert",
					x, at.where, after.folderCursor, after.outcome)
			}
		}
	}

	// A tab with nothing to activate has nothing to click: the New tab's empty state is a line, not a row.
	empty := tabAppWith(nil, tabSessionRows(2), tabNew)
	empty.height = 20
	if after, cmd := clickTab(empty, 5, frameLineOf(t, empty, folderEmptyMessage)); !sameSelection(after, empty) || cmd != nil {
		t.Errorf("a click on the %q line decided %+v, want a row-less tab to have nothing to activate", folderEmptyMessage, after.outcome)
	}
}

// Mouse reporting is a property of what the model renders, like the alternate screen beside it: every
// frame asks for ALL-MOTION reporting — the mode that reports bare pointer movement, where cell motion
// reports movement only while a button is held — on either tab and whether or not the viewport is
// known. It is unconditional: nothing in the model consults a flag, a config key or the environment.
func TestTabViewAlwaysEnablesAllMotionMouseReporting(t *testing.T) {
	for _, tab := range []tabKind{tabNew, tabReconnect} {
		for _, height := range []int{0, 24} {
			m := tabAppWith(tabFolderRows(3), tabSessionRows(3), tab)
			m.height = height
			if got := m.View().MouseMode; got != tea.MouseModeAllMotion {
				t.Errorf("tab %v at height %d: view mouse mode = %v, want all-motion reporting (%v)",
					tab, height, got, tea.MouseModeAllMotion)
			}
		}
	}
}

// --- the frame: glued edges, footer, chrome ---

// The footer line is EXACTLY `Esc to cancel` — no key legend, no second shortcut.
func TestTabFooterIsExactlyEscToCancel(t *testing.T) {
	for _, tab := range []tabKind{tabNew, tabReconnect} {
		m := tabAppWith(tabFolderRows(3), tabSessionRows(3), tab)
		m.height = 20
		lines := plainLines(m.View().Content)
		if got := lines[len(lines)-1]; got != tabFooter {
			t.Errorf("tab %v: last line = %q, want exactly %q (no key legend beside it)", tab, got, tabFooter)
		}
		if strings.Contains(m.View().Content, "ctrl+a") {
			t.Errorf("tab %v: frame = %q, want no Ctrl+A hint anywhere", tab, m.View().Content)
		}
	}
}

// The frame's shape at a known height: a blank line, the tab bar, a blank line — glued to the top —
// then the rows, filler, and the footer on the viewport's LAST line. The blank line above the footer
// (the requirement slice 087 inverted) is asserted directly.
func TestTabFrameShapeIsGluedAtBothEdges(t *testing.T) {
	for _, tab := range []tabKind{tabNew, tabReconnect} {
		for _, height := range []int{10, 15, 24, 40} {
			m := tabAppWith(tabFolderRows(3), tabSessionRows(3), tab)
			m.height = height
			lines := plainLines(m.View().Content)

			if len(lines) != height {
				t.Fatalf("tab %v at height %d: frame is %d lines, want exactly %d (both edges are glued)", tab, height, len(lines), height)
			}
			if lines[0] != "" {
				t.Errorf("tab %v at height %d: line 0 = %q, want a blank line above the tab bar", tab, height, lines[0])
			}
			if !strings.Contains(lines[1], tabLabelNew) || !strings.Contains(lines[1], tabLabelReconnect) {
				t.Errorf("tab %v at height %d: line 1 = %q, want the tab bar glued to the top", tab, height, lines[1])
			}
			if lines[2] != "" {
				t.Errorf("tab %v at height %d: line 2 = %q, want a blank line under the tab bar", tab, height, lines[2])
			}
			if got := lines[height-1]; got != tabFooter {
				t.Errorf("tab %v at height %d: last line = %q, want the footer glued to the bottom", tab, height, got)
			}
			if got := lines[height-2]; got != "" {
				t.Errorf("tab %v at height %d: line above the footer = %q, want a blank line (the shortcuts line is NOT flush against the rows)", tab, height, got)
			}
			// The rows sit between the glued edges, not at either of them.
			if !strings.Contains(m.View().Content, "folder00") && !strings.Contains(m.View().Content, "session00") {
				t.Errorf("tab %v at height %d: frame = %q, want its rows rendered between the glued edges", tab, height, m.View().Content)
			}
		}
	}
}

// Tab chrome: New leftmost then Reconnect, each label space-padded to ` Label `, a single space
// between the two cells, the selected tab in the selected style and the other in the idle one.
func TestTabChrome(t *testing.T) {
	m := tabAppWith(tabFolderRows(2), tabSessionRows(3), tabNew)
	bar := m.tabBar()

	// The text of the bar is the two padded labels with one space between them.
	want := " New   Reconnect (3) " // " New " + " " + " Reconnect (3) "
	if got := plain(bar); got != want {
		t.Errorf("tab bar text = %q, want %q (space-padded labels, one space between the tabs)", got, want)
	}
	if idx := strings.Index(plain(bar), tabLabelNew); idx > strings.Index(plain(bar), tabLabelReconnect) {
		t.Errorf("tab bar = %q, want New before Reconnect", plain(bar))
	}

	styles := newStyleSet(defaultDarkBackground)
	wantSelected := styles.tabSelected.Render(" " + tabLabelNew + " ")
	wantIdle := styles.tabIdle.Render(" " + fmt.Sprintf("%s (%d)", tabLabelReconnect, 3) + " ")
	if !strings.Contains(bar, wantSelected) {
		t.Errorf("tab bar = %q, want the selected New tab rendered with the selected style (%q)", bar, wantSelected)
	}
	if !strings.Contains(bar, wantIdle) {
		t.Errorf("tab bar = %q, want the idle Reconnect tab rendered with the idle style (%q)", bar, wantIdle)
	}

	// Switching the selection swaps which cell carries which style.
	switched := driveTab(m, "right").tabBar()
	if !strings.Contains(switched, styles.tabSelected.Render(" "+fmt.Sprintf("%s (%d)", tabLabelReconnect, 3)+" ")) {
		t.Errorf("tab bar after switching = %q, want Reconnect selected", switched)
	}
	if !strings.Contains(switched, styles.tabIdle.Render(" "+tabLabelNew+" ")) {
		t.Errorf("tab bar after switching = %q, want New idle", switched)
	}
}

// The Reconnect label carries its row count — including 0, which is now a reachable list length.
func TestTabReconnectLabelCarriesItsCount(t *testing.T) {
	for _, n := range []int{0, 1, 7} {
		m := tabAppWith(tabFolderRows(1), tabSessionRows(n), tabNew)
		want := fmt.Sprintf("%s (%d)", tabLabelReconnect, n)
		if got := plain(m.tabBar()); !strings.Contains(got, want) {
			t.Errorf("tab bar = %q, want the Reconnect label to read %q", got, want)
		}
	}
}

// --- CT-25: the frame fits ANY terminal height, on both tabs ---

// On every height from 1 up, both tabs render a frame that fits the viewport and still shows the
// footer. Inline that would merely scroll; inside an alternate screen there is no scrollback, so an
// overflow line — the footer among them — is LOST.
func TestTabFrameFitsEveryTerminalHeight(t *testing.T) {
	for _, tab := range []tabKind{tabNew, tabReconnect} {
		for height := 1; height <= 40; height++ {
			for _, cursor := range []int{0, 15, 29} {
				m := tabAppWith(tabFolderRows(30), tabSessionRows(30), tab)
				m.height = height
				m.folderCursor, m.sessionCursor = cursor, cursor

				frame := m.View().Content
				lines := strings.Split(frame, "\n")
				if len(lines) > height {
					t.Errorf("tab %v at height %d cursor %d: frame is %d lines, want <= %d (an alternate screen has no scrollback — the overflow is LOST, not scrolled)",
						tab, height, cursor, len(lines), height)
				}
				if !strings.Contains(plain(frame), tabFooter) {
					t.Errorf("tab %v at height %d cursor %d: frame %q lost its footer, which must always be visible",
						tab, height, cursor, frame)
				}
			}
		}
	}
}

// The re-derived scroll budget at the new fixed-row cost: seven fixed lines (three glued at the top,
// two reserved indicators, one filler, the footer), a folder row costing one display line and a
// session row three less the one-line separator credit. These are the degeneration heights the frame
// comment names.
func TestTabWindowBudgetEdges(t *testing.T) {
	// Height 0 => no viewport known => every row.
	if top, bottom := tabWindow(10, 0, 0, folderRowsPer, folderRowGap); top != 0 || bottom != 10 {
		t.Errorf("tabWindow at height 0 = [%d,%d), want [0,10) (no size yet shows every row)", top, bottom)
	}
	// The New tab shows zero rows at heights 1-7 and its first row at 8.
	for height := 1; height <= 7; height++ {
		if top, bottom := tabWindow(10, 5, height, folderRowsPer, folderRowGap); bottom-top != 0 {
			t.Errorf("New window at height %d = [%d,%d), want an EMPTY window (7 fixed rows leave nothing)", height, top, bottom)
		}
	}
	if _, bottom := tabWindow(10, 0, 8, folderRowsPer, folderRowGap); bottom != 1 {
		t.Errorf("New window at height 8 shows %d rows, want 1", bottom)
	}
	if _, bottom := tabWindow(10, 0, 12, folderRowsPer, folderRowGap); bottom != 5 {
		t.Errorf("New window at height 12 shows %d rows, want 5", bottom)
	}
	// The Reconnect tab shows zero rows at heights 1-8 and its first row at 9; a second row costs
	// three more lines.
	for height := 1; height <= 8; height++ {
		if top, bottom := tabWindow(10, 5, height, sessionRowsPer, sessionRowGap); bottom-top != 0 {
			t.Errorf("Reconnect window at height %d = [%d,%d), want an EMPTY window (a session row costs %d display lines)", height, top, bottom, sessionRowsPer)
		}
	}
	if _, bottom := tabWindow(10, 0, 9, sessionRowsPer, sessionRowGap); bottom != 1 {
		t.Errorf("Reconnect window at height 9 shows %d rows, want 1", bottom)
	}
	if _, bottom := tabWindow(10, 0, 12, sessionRowsPer, sessionRowGap); bottom != 2 {
		t.Errorf("Reconnect window at height 12 shows %d rows, want 2", bottom)
	}
}

// The scroll indicators appear exactly when rows are hidden, and sit INSIDE the glued edges:
// the ↑ immediately above the first rendered row (line 3, right under the tab bar's blank line) and
// the ↓ immediately below the last, above the filler.
func TestTabScrollIndicatorsMarkTheRowBlock(t *testing.T) {
	// A tall list in a short viewport with the cursor in the middle hides rows on both sides.
	m := tabAppWith(tabFolderRows(30), nil, tabNew)
	m.height = 14
	m.folderCursor = 15
	lines := plainLines(m.View().Content)

	if lines[3] != "↑" {
		t.Errorf("line 3 = %q, want the ↑ indicator immediately above the first row", lines[3])
	}
	first, last := 4, 0
	for i, l := range lines {
		if strings.Contains(l, "folder") {
			last = i
		}
	}
	if !strings.Contains(lines[first], "folder") {
		t.Errorf("line %d = %q, want the first rendered row directly under the ↑ indicator", first, lines[first])
	}
	if lines[last+1] != "↓" {
		t.Errorf("line %d = %q, want the ↓ indicator immediately below the last row", last+1, lines[last+1])
	}
	if lines[last+2] != "" {
		t.Errorf("line %d = %q, want the filler to start below the ↓ indicator", last+2, lines[last+2])
	}

	// A list that fits shows neither indicator.
	fits := tabAppWith(tabFolderRows(3), nil, tabNew)
	fits.height = 24
	if frame := plain(fits.View().Content); strings.Contains(frame, "↑") || strings.Contains(frame, "↓") {
		t.Errorf("frame = %q, want no scroll indicator when every row fits", frame)
	}

	// The Reconnect tab windows the same way, and the selected row stays inside the window.
	rec := tabAppWith(nil, tabSessionRows(30), tabReconnect)
	rec.height = 16
	rec.sessionCursor = 20
	frame := plain(rec.View().Content)
	if !strings.Contains(frame, "session20") {
		t.Errorf("frame = %q, want the selected row session20 inside the window", frame)
	}
	if !strings.Contains(frame, "↑") || !strings.Contains(frame, "↓") {
		t.Errorf("frame = %q, want both scroll indicators with 30 rows in a 16-row viewport", frame)
	}
	if strings.Contains(frame, "session00") {
		t.Errorf("frame = %q, want the rows above the window scrolled out", frame)
	}
}

// --- rows ---

// A Reconnect row renders as a bold title over a muted ` · `-joined metadata line built from the
// INJECTED reference instant (not the wall clock) and the cwd rendered relative-under-/work. The
// selected row carries the accent chevron; an unselected one indents to align.
func TestTabSessionRowRender(t *testing.T) {
	rows := []sessionRow{
		{title: "fix the bug", cwd: "/work/proj", lastActivityAt: fixedNow.Add(-2 * time.Hour), name: "claude"},
		{title: "claude-2", cwd: "/work/other", lastActivityAt: fixedNow.Add(-25 * time.Hour), name: "claude-2"},
	}
	m := tabAppWith(nil, rows, tabReconnect)
	m.height = 24
	lines := m.View().Content
	plainL := plainLines(lines)

	// Rows start on line 3 (blank, tab bar, blank), two lines each with a blank separator between.
	title, meta := plainL[3], plainL[4]
	if !strings.Contains(title, chevron) || !strings.Contains(title, "fix the bug") {
		t.Errorf("selected title line = %q, want the chevron + the row's title", title)
	}
	if !strings.Contains(strings.Split(lines, "\n")[3], "\x1b[") {
		t.Errorf("selected title line = %q, want the accent/bold styling", strings.Split(lines, "\n")[3])
	}
	if meta != chevronBlank+"2 hours ago · proj" {
		t.Errorf("metadata line = %q, want %q (relative to the INJECTED now, cwd rendered under /work)", meta, chevronBlank+"2 hours ago · proj")
	}
	if plainL[5] != "" {
		t.Errorf("line 5 = %q, want the blank separator BETWEEN rows", plainL[5])
	}
	// The unselected row indents by the chevron width and carries no chevron rune.
	unselected := plainL[6]
	if strings.Contains(unselected, strings.TrimSpace(chevron)) {
		t.Errorf("unselected title line = %q, must NOT carry the chevron rune", unselected)
	}
	if !strings.HasPrefix(unselected, chevronBlank) {
		t.Errorf("unselected title line = %q, want it indented by the chevron width", unselected)
	}
	if plainL[7] != chevronBlank+"1 day ago · other" {
		t.Errorf("second metadata line = %q, want the humanized 1-day-old activity", plainL[7])
	}
}

// The injected reference instant is what the metadata is measured against: the SAME rows rendered
// against a `now` a day later read a day older. A render that reached for the wall clock could not
// tell these two apart.
func TestTabSessionRowUsesTheInjectedInstant(t *testing.T) {
	rows := []sessionRow{{title: "s", cwd: "/work/proj", lastActivityAt: fixedNow.Add(-time.Hour), name: "s"}}

	early := newTabApp(tabAppInput{sessions: rows, tab: tabReconnect, now: fixedNow})
	late := newTabApp(tabAppInput{sessions: rows, tab: tabReconnect, now: fixedNow.Add(48 * time.Hour)})
	early.height, late.height = 24, 24

	if got := plain(early.View().Content); !strings.Contains(got, "1 hour ago") {
		t.Errorf("frame = %q, want `1 hour ago` against the injected now", got)
	}
	if got := plain(late.View().Content); !strings.Contains(got, "2 days ago") {
		t.Errorf("frame = %q, want `2 days ago` against an injected now two days later", got)
	}
}

// A New row renders as ONE bold line — the folder's display label, chevroned when selected and
// indented otherwise. The launch cwd is not rendered; it is what Enter carries.
func TestTabFolderRowRender(t *testing.T) {
	m := tabAppWith(tabFolderRows(3), nil, tabNew)
	m.height = 24
	lines := plainLines(m.View().Content)

	if lines[3] != chevron+"folder00" {
		t.Errorf("line 3 = %q, want the selected folder row %q", lines[3], chevron+"folder00")
	}
	if lines[4] != chevronBlank+"folder01" {
		t.Errorf("line 4 = %q, want the next folder row indented by the chevron width (one line per row, no separator)", lines[4])
	}
	if strings.Contains(strings.Join(lines, "\n"), "Cand00") {
		t.Errorf("frame = %q, want the display label rendered, not the launch cwd", strings.Join(lines, "\n"))
	}
}

// --- edges ---

// An empty Reconnect tab is a real state now that the synthetic rows are gone: it renders (with a
// count of 0), Enter does nothing, and the arrows are inert.
func TestTabEmptyReconnectTab(t *testing.T) {
	m := tabAppWith(tabFolderRows(2), nil, tabReconnect)
	m.height = 20

	frame := plain(m.View().Content)
	if !strings.Contains(frame, "Reconnect (0)") {
		t.Errorf("frame = %q, want the Reconnect label to show a count of 0", frame)
	}
	if !strings.Contains(frame, tabFooter) {
		t.Errorf("frame = %q, want the footer on an empty tab", frame)
	}
	if lines := plainLines(m.View().Content); len(lines) != 20 {
		t.Errorf("empty tab frame is %d lines, want the viewport's 20 (still glued at both edges)", len(lines))
	}

	// Enter does nothing: the program issues no command (so it does not quit) and records no
	// decision — and it does not index off the end of an empty list to find that out.
	entered, cmd := pressTab(m, "enter")
	if cmd != nil {
		t.Errorf("Enter on an empty list issued a command, want the program still running")
	}
	if entered.outcome != (outcome{}) {
		t.Errorf("Enter on an empty list recorded outcome %+v, want none", entered.outcome)
	}
	// The arrows are inert.
	moved := driveTab(m, "down", "down", "up")
	if moved.sessionCursor != 0 {
		t.Errorf("cursor after moving on an empty list = %d, want 0", moved.sessionCursor)
	}
}

// Without --omit-current-folder the New tab cannot empty, and this is the invariant that makes it so
// rather than a branch inside the program: the launch-folder builder yields at least the target row
// even when the candidate list is empty.
func TestFolderRowsAreNeverEmptyWithoutTheFlag(t *testing.T) {
	entries, cursor := buildFolderEntries(nil, "/work/Other", "/work/Other", false)
	if len(entries) != 1 || cursor != 0 {
		t.Fatalf("buildFolderEntries(nil) = %d rows at cursor %d, want exactly 1 row at cursor 0", len(entries), cursor)
	}
	if entries[0].launchCwd != "/work/Other" {
		t.Errorf("the single row launches %q, want the target folder /work/Other", entries[0].launchCwd)
	}
}

// R2: an empty New tab — reachable when --omit-current-folder drops the only row a candidate-less env
// would have had — renders its empty state instead of a blank row block, keeps the frame glued at both
// edges, and stays inert: Enter records nothing and the arrows do not walk off the end.
func TestTabEmptyNewTabRendersTheEmptyState(t *testing.T) {
	m := tabAppWith(nil, tabSessionRows(2), tabNew)
	m.height = 20

	frame := plain(m.View().Content)
	if !strings.Contains(frame, folderEmptyMessage) {
		t.Errorf("frame = %q, want the %q empty state", frame, folderEmptyMessage)
	}
	if !strings.Contains(frame, tabFooter) {
		t.Errorf("frame = %q, want the footer on an empty tab", frame)
	}
	if lines := plainLines(m.View().Content); len(lines) != 20 {
		t.Errorf("empty New tab frame is %d lines, want the viewport's 20 (still glued at both edges)", len(lines))
	}

	entered, cmd := pressTab(m, "enter")
	if cmd != nil || entered.outcome != (outcome{}) {
		t.Errorf("Enter on the empty New tab issued %v recording %+v, want the program still running with no decision", cmd, entered.outcome)
	}
	if moved := driveTab(m, "down", "down", "up"); moved.folderCursor != 0 {
		t.Errorf("cursor after moving on the empty New tab = %d, want 0", moved.folderCursor)
	}

	// The empty state belongs to the New tab alone: switching to Reconnect leaves it behind.
	if got := plain(driveTab(m, "right").View().Content); strings.Contains(got, folderEmptyMessage) {
		t.Errorf("Reconnect frame = %q, want no New-tab empty state", got)
	}
}

// Height 0 means "no viewport known": the frame renders every row unbounded and is NOT padded down
// to a glued bottom, because there is no bottom to glue to. The single blank line above the footer
// stays.
func TestTabHeightZeroRendersUnboundedAndUnpadded(t *testing.T) {
	m := tabAppWith(tabFolderRows(12), nil, tabNew) // height stays 0
	lines := plainLines(m.View().Content)

	// blank + tab bar + blank + 12 rows + blank + footer = 17 lines, with no filler beyond the one.
	if len(lines) != 17 {
		t.Fatalf("height-0 frame is %d lines (%q), want 17 (every row, one blank above the footer, no padding)", len(lines), lines)
	}
	for i := 0; i < 12; i++ {
		if !strings.Contains(lines[3+i], fmt.Sprintf("folder%02d", i)) {
			t.Errorf("line %d = %q, want row folder%02d (height 0 shows every row)", 3+i, lines[3+i], i)
		}
	}
	if lines[15] != "" || lines[16] != tabFooter {
		t.Errorf("frame tail = %q, want a single blank line then the footer", lines[15:])
	}
}

// Two renders of the same state are identical full frames — the model never emits cumulative
// history, which is what lets Bubble Tea repaint in place.
func TestTabViewIndependentFrames(t *testing.T) {
	m := tabAppWith(tabFolderRows(3), tabSessionRows(3), tabReconnect)
	m.height = 20
	if first, second := m.View().Content, m.View().Content; first != second {
		t.Errorf("two renders of the same state must be identical full frames:\n%q\n%q", first, second)
	}
}

// D163 lives in the MODEL: every frame the picker renders is an alternate-screen view, on either tab
// and whether or not the viewport is known.
func TestTabViewIsAlwaysAlternateScreen(t *testing.T) {
	for _, tab := range []tabKind{tabNew, tabReconnect} {
		for _, height := range []int{0, 24} {
			m := tabAppWith(tabFolderRows(3), tabSessionRows(3), tab)
			m.height = height
			if !m.View().AltScreen {
				t.Errorf("tab %v at height %d: view is not alt-screen, want the picker to hold the whole screen", tab, height)
			}
		}
	}
}

// The picker asks the terminal for its background colour — the ONE thing it needs the terminal to
// tell it — and rebuilds its whole palette from the answer. Until the answer lands, and forever when
// none comes (`kc session > file` is a permanent no-answer case), it renders on the stated default.
func TestTabPaletteDefaultsDarkAndRebuildsOnTheAnswer(t *testing.T) {
	m := tabAppWith(tabFolderRows(2), tabSessionRows(2), tabNew)

	cmd := m.Init()
	if cmd == nil || cmd() != tea.RequestBackgroundColor() {
		t.Fatalf("Init issued %v, want the background-colour query", cmd)
	}
	if got, want := m.styles.selectedTitle.GetForeground(), newStyleSet(defaultDarkBackground).selectedTitle.GetForeground(); got != want {
		t.Errorf("accent before any answer = %v, want the default palette's %v", got, want)
	}

	lit, _ := m.Update(tea.BackgroundColorMsg{Color: lipgloss.Color("#ffffff")})
	if got, want := lit.(tabApp).styles.selectedTitle.GetForeground(), newStyleSet(false).selectedTitle.GetForeground(); got != want {
		t.Errorf("accent after a LIGHT background answer = %v, want the light palette's %v", got, want)
	}
	dark, _ := m.Update(tea.BackgroundColorMsg{Color: lipgloss.Color("#000000")})
	if got, want := dark.(tabApp).styles.selectedTitle.GetForeground(), newStyleSet(true).selectedTitle.GetForeground(); got != want {
		t.Errorf("accent after a DARK background answer = %v, want the dark palette's %v", got, want)
	}
}

// The viewport height is recorded from tea.WindowSizeMsg and crosses a tab switch — one height for
// the whole program, so a tab reached by switching never renders as though it had no size.
func TestTabHeightCrossesTabSwitch(t *testing.T) {
	const height = 18
	m := tabAppWith(tabFolderRows(30), tabSessionRows(30), tabNew)
	sized, _ := m.Update(tea.WindowSizeMsg{Width: 80, Height: height})
	switched := driveTab(sized.(tabApp), "right")

	if switched.height != height {
		t.Errorf("height after the tab switch = %d, want %d", switched.height, height)
	}
	if lines := strings.Split(switched.View().Content, "\n"); len(lines) != height {
		t.Errorf("Reconnect frame after the switch is %d lines, want %d (30 rows must be windowed, not dumped)", len(lines), height)
	}
}

// altScreenEnter / altScreenLeave are the DECSET/DECRST sequences for the alternate screen buffer
// (mode 1049 — save the cursor, switch to the alternate buffer, and back). Asserted as literals
// because they are what the terminal actually receives.
const (
	altScreenEnter = "\x1b[?1049h"
	altScreenLeave = "\x1b[?1049l"
)

// The DECSET/DECRST sequences Bubble Tea writes for tea.MouseModeAllMotion: mode 1003 (any-event
// tracking, the one that reports bare motion) and mode 1006 (SGR extended coordinates). Asserted as
// literals because they are what the terminal actually receives.
const (
	mouseAnyEventOn  = "\x1b[?1003h"
	mouseSgrOn       = "\x1b[?1006h"
	mouseAnyEventOff = "\x1b[?1003l"
	mouseSgrOff      = "\x1b[?1006l"
)

// Mouse reporting goes on for the picker's lifetime and OFF again before it quits. Asserted against the
// bytes the REAL renderer wrote (teatest), like the alternate-screen pair above, because the outcome
// execs `tmux attach`: that replaces the process image, so a reporting mode left set would be inherited
// by the operator's tmux client.
func TestTabProgramTurnsMouseReportingOnThenOff(t *testing.T) {
	m := tabAppWith(tabFolderRows(3), nil, tabNew)
	tm := teatest.NewTestModel(t, m, teatest.WithInitialTermSize(80, 24))
	tm.Send(keyMsg("enter"))

	out, err := io.ReadAll(tm.FinalOutput(t, teatest.WithFinalTimeout(3*time.Second)))
	if err != nil {
		t.Fatalf("read final output: %v", err)
	}
	got := string(out)
	for _, want := range []string{mouseAnyEventOn, mouseSgrOn, mouseAnyEventOff, mouseSgrOff} {
		if !strings.Contains(got, want) {
			t.Errorf("program output = %q, want it to carry %q", got, want)
		}
	}
	if on, off := strings.Index(got, mouseAnyEventOn), strings.LastIndex(got, mouseAnyEventOff); off < on {
		t.Errorf("program output = %q, want the any-event RESET (%q) after the enable (%q)", got, mouseAnyEventOff, mouseAnyEventOn)
	}
}

// Drive the program through the REAL Bubble Tea event loop (teatest) headlessly — a tab switch, a
// move and Enter — and assert it finishes with the expected outcome and that the renderer emitted
// both tabs' chrome.
//
// The alternate screen D163 asks for is asserted here too: it is a property of what the model
// renders rather than a program option a RunPicker fake could not see, so the sandbox can hold it.
// The program enters the alternate screen and leaves it again before quitting, which is what lets
// applyOutcome exec `tmux attach` on a restored terminal.
//
// Re-homed from the program this one replaces, which carried the same proof.
func TestTabProgramTeatest(t *testing.T) {
	m := tabAppWith(tabFolderRows(3), tabSessionRows(3), tabNew)
	tm := teatest.NewTestModel(t, m, teatest.WithInitialTermSize(80, 24))

	tm.Send(keyMsg("right")) // New -> Reconnect
	tm.Send(keyMsg("down"))
	tm.Send(keyMsg("enter"))

	final := tm.FinalModel(t, teatest.WithFinalTimeout(3*time.Second)).(tabApp)
	if final.outcome.kind != outcomeOpen || final.outcome.name != "claude-01" {
		t.Fatalf("final outcome = %+v, want an open of claude-01 (right, down, enter)", final.outcome)
	}

	out, err := io.ReadAll(tm.FinalOutput(t, teatest.WithFinalTimeout(3*time.Second)))
	if err != nil {
		t.Fatalf("read final output: %v", err)
	}
	if !strings.Contains(plain(string(out)), tabLabelNew) || !strings.Contains(plain(string(out)), tabLabelReconnect) {
		t.Errorf("program output must have rendered the tab bar; got %q", out)
	}
	if !strings.Contains(string(out), altScreenEnter) {
		t.Errorf("program output = %q, want it to have entered the alternate screen (%q)", out, altScreenEnter)
	}
	if !strings.Contains(string(out), altScreenLeave) {
		t.Errorf("program output = %q, want the alternate screen left before the program quit (%q)", out, altScreenLeave)
	}
}

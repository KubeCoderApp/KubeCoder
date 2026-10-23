package sessioncli

import (
	"fmt"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"
)

// tabApp is the two-tab (New | Reconnect) alternate-screen Bubble Tea program behind the reworked
// `kc session` connect surface: ONE program holding BOTH tabs resident — New, the launch-folder rows
// a session is created in, and Reconnect, the cross-folder session rows an existing session is
// opened from — with the left/right arrows switching between them and no view routing in between.
//
// It is the package's ONE interactive program, and it DECIDES without ever acting. It records an
// outcome and quits, and the CALLER performs every effect that outcome implies once the terminal is
// restored (applyOutcome, cli.go) — the localhost Start / open-existing calls, the tmux attach exec
// (which replaces the process image, so it must run on a clean, non-alt-screen tty), and every
// stderr write, a warning raised before the program among them.
//
// It makes NO external call at all. Both tabs' rows, both cursors and the reference instant the
// relative last-activity renders against are supplied by the caller (runPicker, cli.go), so nothing
// inside it reads the clock or the network — and neither tab can be caught mid-fetch, because there
// is no fetch to catch.
type tabApp struct {
	// tab is the tab on screen. Both tabs are resident, so switching only changes what the frame
	// renders — no rows are rebuilt and nothing is fetched.
	tab tabKind

	// The two tabs' rows and their INDEPENDENT cursors: switching away and back must leave the other
	// tab's highlight exactly where the operator left it. Each cursor is an index into its own tab's
	// rows, and 0 on an empty list.
	folders       []folderEntry
	folderCursor  int
	sessions      []sessionRow
	sessionCursor int

	// pointerX/pointerY is where the pointer last reported itself (tea.MouseMotionMsg) and the only
	// pointer state kept. A NEGATIVE Y is "no pointer has been reported", which hitTest already
	// resolves to no hit, so it needs no flag beside it; newTabApp seeds it.
	pointerX, pointerY int

	// The row the POINTER is over, which is where the chevron sits while it is set: hovering says
	// whether the pointer is on a row at all, so the zero value is "over no row" and hoverRow is read
	// only through it. Both are DERIVED from the pointer against the frame as it stands, re-resolved
	// after every message (resolveHover) rather than carried across them — a cursor move, a tab switch
	// and a resize each re-lay the frame under a pointer that did not move, and the chevron has to
	// travel with the row block or it names a row a press would miss.
	hovering bool
	hoverRow int

	// now is the reference instant a Reconnect row's relative last-activity renders against. It is
	// INJECTED rather than read from the clock here, so a test pins the render against a fixed
	// instant instead of racing the wall clock.
	now time.Time

	// warning is a stderr line raised BEFORE the program started, carried out with whatever the
	// operator decides so the caller prints it on a restored terminal — a stderr write into a live
	// alt-screen frame corrupts it.
	warning string

	// height is the viewport row count, from tea.WindowSizeMsg. 0 means the program has no size:
	// either it has not landed yet — Bubble Tea kicks the initial size query off asynchronously as
	// the renderer starts, so an early frame can be written before the message arrives — or it never
	// will, because that query bails when the program's OUTPUT is not a terminal, while the picker
	// gates on STDIN being one (`kc session > file` is exactly that case, permanently). With no known
	// viewport there is no bottom edge to glue the footer to and no bound to fit, so a height-0 frame
	// renders every row unbounded and unpadded; see tabWindow() and View().
	height  int
	outcome outcome

	// styles is the rendered palette, held as MODEL STATE because Lip Gloss has no adaptive colour
	// type: it starts on defaultDarkBackground and is rebuilt when the terminal answers the
	// background-colour query Init asks (tea.BackgroundColorMsg). The picker is the only `kc` surface
	// that asks — the query rides the program, so no other verb pays for it.
	styles styleSet
}

// tabKind is which of the two tabs is selected. The order IS the on-screen order: New is leftmost
// and Reconnect sits to its right.
type tabKind int

const (
	tabNew       tabKind = iota // the launch-folder rows: Enter creates a session in the highlighted folder
	tabReconnect                // the session rows: Enter opens the highlighted session
)

// tabCount is how many tabs the bar holds, and the bound the left/right selection is clamped into.
const tabCount = 2

// outcomeKind is the decision the program quit with. The caller switches on it and performs the
// effect (applyOutcome, cli.go); nothing else may.
type outcomeKind int

const (
	// outcomeCancel closes doing nothing: Esc/Ctrl+C on either tab. It is the ZERO value, so a
	// program that quit without deciding anything closes rather than acting — and it is the kind
	// that carries no cwd, which is what keeps a close from ever reaching a Start.
	outcomeCancel outcomeKind = iota
	// outcomeOpen opens the named existing session (the Reconnect tab).
	outcomeOpen
	// outcomeCreate creates a fresh session in cwd (the New tab).
	outcomeCreate
)

// outcome is what the program decided, carried out to the caller so every effect runs on a restored
// terminal: the action, its target, and any warning raised before the program started (which the
// caller prints to stderr only AFTER the restore).
type outcome struct {
	kind    outcomeKind
	name    string // outcomeOpen: the tmux session name to open
	cwd     string // outcomeCreate: the resolved launch cwd
	warning string // a deferred stderr line, printed by the caller after the terminal is restored
}

// sessionRow is one Reconnect-tab row: exactly what the two-line render and the open need, and
// nothing else.
//
// It carries NO synthetic-row marker and NO action discriminator. With the `Start new session` /
// `Exit` rows gone (New is the new-session path and Esc is exit), every row on a tab means the same
// thing as every other row on it, so there is nothing left for a per-row action to select.
type sessionRow struct {
	title          string    // the worker-derived session title, required and never empty on the wire
	cwd            string    // the recorded (absolute) cwd; rendered relative-under-/work (displayCwd)
	lastActivityAt time.Time // rendered relative to the program's injected `now`
	name           string    // the tmux session name to open
}

// tabAppInput is everything the program is constructed with. It is a struct rather than a parameter
// list because the two tabs contribute a symmetric pair each, and a positional call site is where
// that symmetry gets mixed up.
//
// Each cursor is an index into its own tab's rows — 0 on an empty list. The caller computes them
// (the New tab pre-highlights its target folder; the Reconnect tab opens on the session the
// invocation is most likely to want) and the program takes them as given.
type tabAppInput struct {
	folders       []folderEntry // the New tab's rows, in discovery order
	folderCursor  int
	sessions      []sessionRow // the Reconnect tab's rows, most-recently-active first
	sessionCursor int
	tab           tabKind   // the tab the program opens on
	now           time.Time // the reference instant for the relative last-activity render
	warning       string    // a stderr line raised before the program, carried out with the outcome
}

// newTabApp builds the program from its caller-resolved inputs.
func newTabApp(in tabAppInput) tabApp {
	return tabApp{
		tab:           in.tab,
		folders:       in.folders,
		folderCursor:  in.folderCursor,
		sessions:      in.sessions,
		sessionCursor: in.sessionCursor,
		now:           in.now,
		warning:       in.warning,
		styles:        newStyleSet(defaultDarkBackground),
		pointerY:      -1, // no pointer reported yet; hitTest resolves a negative Y to no hit
	}
}

// Init asks the terminal for its background colour, the one thing the picker needs the terminal to
// tell it: Lip Gloss resolves a light/dark pair from a bool rather than at render time, so the
// answer arrives as a message and rebuilds the style set (Update). An unanswered query leaves the
// default palette standing, which is the whole of what happens when the output is not a terminal.
func (m tabApp) Init() tea.Cmd { return tea.RequestBackgroundColor }

// Update is the Elm loop: the size message records the viewport height (one height for both tabs,
// so a tab switch cannot reach a frame that does not know its viewport), the background-colour
// answer rebuilds the palette, the keymap is shared, the scroll wheel moves the selected tab's
// cursor, a click acts on what it lands on and bare pointer motion records where the pointer is.
// Every other mouse message the picker's reporting mode delivers falls through inert, as every
// unbound key does. The program issues no commands but tea.Quit.
//
// EVERY message then ends in resolveHover, which is the one place the hover is set: a message that
// re-lays the frame — a cursor move, a tab switch, a resize — moves the row block under a pointer
// that did not move, so the hover has to be re-resolved against the frame the operator is now
// looking at rather than kept from the frame it was resolved against.
func (m tabApp) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	var cmd tea.Cmd
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.height = msg.Height
	case tea.BackgroundColorMsg:
		m.styles = newStyleSet(msg.IsDark())
	case tea.KeyPressMsg:
		m, cmd = m.onKey(msg)
	case tea.MouseWheelMsg:
		m = m.onWheel(msg)
	case tea.MouseClickMsg:
		m, cmd = m.onClick(msg)
	case tea.MouseMotionMsg:
		m = m.onMotion(msg)
	}
	return m.resolveHover(), cmd
}

// resolveHover re-derives the hover from the pointer through the SAME hit test the click uses, so the
// chevron can never mark a row a press would miss. Over anything that is not a row — an inert line,
// the tab bar, a tab with no rows, a frame that has shrunk out from under the pointer — it leaves the
// hover clear, which returns the chevron to the cursor row and restores exactly the rendering the
// picker had before any pointer arrived.
//
// Rows alone get the affordance. A tab carries no chevron and a click on one merely switches tabs, so
// it carries none of the risk a whole-line row target does.
func (m tabApp) resolveHover() tabApp {
	h := m.hitTest(m.pointerX, m.pointerY)
	m.hovering, m.hoverRow = h.kind == hitRow, h.row
	return m
}

// onKey is the whole keymap: left/right switch tabs, up/down move the selected tab's cursor,
// Home/End jump it to the first and last row, Enter chooses, and Esc/Ctrl+C close the program.
// Anything else — Ctrl+A included, which the surface this replaces used for a scoping toggle that no
// longer exists — falls through inert.
//
// up/down keep their k/j aliases from the program this replaces, so the rework removes no binding
// the operator already has. The tab switch has no vim alias because there was no tab switch to
// alias: inventing one is a new binding, not a preserved one. Home/End get none either, and no
// PgUp/PgDn rides along with them.
//
// The tab bar needs no Home/End of its own: there are two tabs and left/right already reach both.
func (m tabApp) onKey(msg tea.KeyPressMsg) (tabApp, tea.Cmd) {
	switch msg.String() {
	case "left":
		return m.switchTab(-1), nil
	case "right":
		return m.switchTab(1), nil
	case "up", "k":
		return m.move(-1), nil
	case "down", "j":
		return m.move(1), nil
	case "home":
		return m.moveTo(0), nil
	case "end":
		return m.moveTo(m.rowCount() - 1), nil
	case "enter":
		return m.choose()
	case "esc", "ctrl+c":
		return m.finish(outcome{kind: outcomeCancel})
	}
	return m, nil
}

// onWheel is the scroll wheel: one row per event on the SELECTED tab's cursor, up or down. The picker
// keeps no scroll offset — tabWindow derives the visible window from the cursor — so scrolling the
// list IS moving the cursor, and the cursor can never leave the window it is scrolling.
//
// The wheel is NOT hit-tested: the picker owns the whole alternate screen and has exactly one row
// list on it, so a wheel event anywhere in the frame moves that list. The horizontal wheel carries
// nothing to move here and falls through inert.
func (m tabApp) onWheel(msg tea.MouseWheelMsg) tabApp {
	switch msg.Button {
	case tea.MouseWheelUp:
		return m.move(-1)
	case tea.MouseWheelDown:
		return m.move(1)
	}
	return m
}

// onClick is the left-button PRESS: one press, one action, against the frame that was on screen when
// it arrived. A click on a row does exactly what Enter on that row does — a create in the clicked
// folder, an open of the clicked session — whether or not it was the highlighted row; a click on a
// tab label selects that tab, which is all there is to do to a tab. Anything else the pointer can
// land on is inert, as every unbound key is.
//
// It acts on the press and NOT on the release, which is what makes one press one action; the other
// buttons carry nothing here.
func (m tabApp) onClick(msg tea.MouseClickMsg) (tabApp, tea.Cmd) {
	if msg.Button != tea.MouseLeft {
		return m, nil
	}
	switch h := m.hitTest(msg.X, msg.Y); h.kind {
	case hitRow:
		return m.moveTo(h.row).choose()
	case hitTab:
		return m.selectTab(h.tab), nil
	}
	return m, nil
}

// onMotion is bare pointer movement, the one thing all-motion reporting is enabled for: it records
// where the pointer now is and nothing else, leaving resolveHover to turn that into the hover. Motion
// is the ONLY message that moves the pointer — a click, a release and a wheel notch all carry a
// position too, but reading it out of them would give the horizontal wheel and the non-left buttons
// an effect on the frame, and those are inert.
func (m tabApp) onMotion(msg tea.MouseMotionMsg) tabApp {
	m.pointerX, m.pointerY = msg.X, msg.Y
	return m
}

// switchTab steps the tab selection by delta, CLAMPED at both ends rather than wrapping: with two
// tabs a wrap would send Left from the leftmost tab to the rightmost, which reads as a jump rather
// than a step. The row cursors clamp the same way, so both arrow pairs behave alike at their edges.
func (m tabApp) switchTab(delta int) tabApp {
	return m.selectTab(tabKind(clampCursor(int(m.tab)+delta, tabCount)))
}

// selectTab puts the selection on tab t — the arrows and a tab click both land here.
func (m tabApp) selectTab(t tabKind) tabApp {
	m.tab = t
	return m
}

// move steps the SELECTED tab's cursor by delta and moveTo puts it on row i — both clamped into that
// tab's rows, leaving the other tab's cursor untouched. EVERY cursor binding goes through moveTo (the
// arrows, Home/End, the wheel, and the click that resolved to a row), so they clamp identically, and
// on an empty list clampCursor pins the cursor at 0, so all of them are inert there rather than
// walking off the end.
func (m tabApp) move(delta int) tabApp { return m.moveTo(m.cursor() + delta) }

func (m tabApp) moveTo(i int) tabApp {
	if m.tab == tabNew {
		m.folderCursor = clampCursor(i, len(m.folders))
		return m
	}
	m.sessionCursor = clampCursor(i, len(m.sessions))
	return m
}

// cursor and rowCount read the SELECTED tab's cursor and its row count, so a binding that moves the
// cursor states the move once instead of repeating the tab split.
func (m tabApp) cursor() int {
	if m.tab == tabNew {
		return m.folderCursor
	}
	return m.sessionCursor
}

func (m tabApp) rowCount() int {
	if m.tab == tabNew {
		return len(m.folders)
	}
	return len(m.sessions)
}

// clampCursor clamps i into [0, n-1] (0 for an empty list). Shared by the row cursors and the tab
// selection, so both arrow pairs behave identically at their edges.
func clampCursor(i, n int) int {
	if i < 0 || n == 0 {
		return 0
	}
	if i >= n {
		return n - 1
	}
	return i
}

// choose is Enter: it turns the highlighted row into an outcome and quits — a create in the New
// tab's highlighted launch cwd, an open of the Reconnect tab's highlighted session.
//
// On an EMPTY list it does nothing. That is one rule for both tabs, not a guard bolted onto one of
// them: with the synthetic rows gone a list can genuinely hold no rows, and a tab with no rows has
// nothing to choose. Either tab can reach that state — Reconnect with no sessions, New when
// `--omit-current-folder` suppresses the row a candidate-less env's only one would have been.
func (m tabApp) choose() (tabApp, tea.Cmd) {
	if m.tab == tabNew {
		if len(m.folders) == 0 {
			return m, nil
		}
		return m.finish(outcome{kind: outcomeCreate, cwd: m.folders[m.folderCursor].launchCwd})
	}
	if len(m.sessions) == 0 {
		return m, nil
	}
	return m.finish(outcome{kind: outcomeOpen, name: m.sessions[m.sessionCursor].name})
}

// finish records the decision, attaches the deferred warning and quits. The effect it implies runs
// in the caller, after the program has returned and restored the terminal.
//
// Esc means the SAME thing on both tabs — close, having started and opened nothing — so the two tabs
// need only ONE closing outcome between them, where the surface this replaces kept an exit kind and a
// cancel kind apart. The survivor is outcomeCancel, the kind that carries no cwd: only a create
// outcome carries one, so a close still cannot reach a Start. That guarantee is what the split
// existed to protect, and it survives the collapse.
func (m tabApp) finish(o outcome) (tabApp, tea.Cmd) {
	o.warning = m.warning
	m.outcome = o
	return m, tea.Quit
}

// --- the tab bar ---

// tabLabelNew / tabLabelReconnect are the two tab labels; Reconnect's carries its row count, so an
// empty Reconnect list reads `Reconnect (0)` rather than looking broken.
const (
	tabLabelNew       = "New"
	tabLabelReconnect = "Reconnect"
)

// tabLabels is the bar's two labels in tab order (New leftmost), indexed by tabKind so the bar, the
// selection and the hit test cannot disagree about which tab is which. Reconnect's carries its row
// count. It is the ONE place the labels are built: tabBar renders from it and tabAt measures the
// cells from it, so a click can never select a tab by columns the bar does not occupy.
func (m tabApp) tabLabels() [tabCount]string {
	return [tabCount]string{
		tabNew:       tabLabelNew,
		tabReconnect: fmt.Sprintf("%s (%d)", tabLabelReconnect, len(m.sessions)),
	}
}

// tabCell is one bar cell's text — the label space-padded on both sides — and tabCellGap the single
// space joining the cells. Both the render and the hit test measure the bar through them, so the
// columns tabAt selects on are the columns tabBar drew.
func tabCell(label string) string { return " " + label + " " }

const tabCellGap = " "

// tabBar renders the chrome: each label in its cell, the selected tab in the selected style and the
// other in the idle one, joined by a single space.
func (m tabApp) tabBar() string {
	cells := make([]string, 0, tabCount)
	for i, label := range m.tabLabels() {
		style := m.styles.tabIdle
		if tabKind(i) == m.tab {
			style = m.styles.tabSelected
		}
		cells = append(cells, style.Render(tabCell(label)))
	}
	return strings.Join(cells, tabCellGap)
}

// tabAt resolves a column on the tab-bar line to the tab whose label CELL holds it, walking the same
// cells the bar renders. Only a cell's own columns select it: the space between the cells and every
// column past the last cell hit nothing.
func (m tabApp) tabAt(x int) (tabKind, bool) {
	col := 0
	for i, label := range m.tabLabels() {
		width := lipgloss.Width(tabCell(label))
		if x >= col && x < col+width {
			return tabKind(i), true
		}
		col += width + lipgloss.Width(tabCellGap)
	}
	return 0, false
}

// --- the frame ---
//
// Both tabs render the SAME shape, assembled in ONE place, so the scroll budget is derived from the
// frame that is actually rendered instead of from hand-carried constants that drift away from it
// (#146):
//
//	(blank)   ─┐
//	tab bar    ├─ glued to the TOP of the viewport
//	(blank)   ─┘
//	[↑]        only when rows are hidden above
//	rows…      the windowed row block, scrolling between the glued edges
//	[↓]        only when rows are hidden below
//	(blank)    one filler line, or as many as it takes to push the footer down
//	footer     glued to the BOTTOM of the viewport
//
// The two scroll indicators sit INSIDE the glued edges — between the top blank line and the row
// block, and between the row block and the filler — because they mark the rows, so they travel with
// the rows rather than with the chrome.
//
// There is always at least one blank line between the last row and the footer: the footer is the
// frame's last line, never the line directly under a row.

// The per-row cost of each tab, matching what its renderer actually emits. A Reconnect row is two
// lines (title + metadata) with a blank separator BETWEEN rows, so v rows cost 3v-1 lines; a New row
// is one line with no separator, so v rows cost v.
const (
	sessionRowsPer = 3
	sessionRowGap  = 1
	folderRowsPer  = 1
	folderRowGap   = 0
)

// tabFrameFixedRows is the frame's non-row cost: the three glued top lines (blank, tab bar, blank),
// the two scroll indicators, one filler line and the footer. The budget reserves BOTH indicators
// unconditionally — whether either actually appears depends on the very window the budget is
// computing, so reserving them is what keeps the arithmetic non-circular.
//
// That is a DELIBERATE one-row over-reservation, and its price is stated here rather than
// discovered later: whenever only one indicator shows, the row it was reserving becomes an extra
// filler line instead. Priced per tab, since a session row costs three display lines against a
// folder row's one:
//
//   - the New tab shows zero rows at heights 1-7 and its first row at height 8;
//   - the Reconnect tab shows zero rows at heights 1-8 and its first row at height 9.
//
// Solving it exactly needs a fixed point (assume both indicators, re-expand once the window proves
// one unneeded, re-check) to win one row on terminals under nine rows tall. Not worth the
// circularity. The requirement asks for three things: the frame fits the viewport, the footer stays
// visible on ANY height, and no view degenerates. The first two hold either way; the zero-row
// heights above ARE a degenerate view, and that deviation is considered and accepted.
// tabWindow()'s tests pin these edges.
const tabFrameFixedRows = 7

// tabWindow returns the [top, bottom) row slice the frame shows for n rows at the given cursor and
// viewport height. rowsPer is what ONE row costs in display lines and gap what only appears BETWEEN
// rows (sessionRowsPer/sessionRowGap and folderRowsPer/folderRowGap above), so the row block costs
// rowsPer*v - gap and the budget solves
// rowsPer*v - gap + tabFrameFixedRows <= height for v.
//
// A height of 0 is "no viewport known" (see tabApp.height) and shows every row: there is no bound to
// fit, and rendering nothing instead would blank the picker for good on an output Bubble Tea never
// sizes. Inside an alternate screen that frame can overflow — it is the one frame that may, and the
// only honest option.
//
// A viewport too small for even one row yields an EMPTY window rather than forcing a row on screen:
// inside an alternate screen there is no scrollback, so a frame taller than the viewport loses its
// overflow lines — the footer among them — instead of scrolling them.
func tabWindow(n, cursor, height, rowsPer, gap int) (int, int) {
	if height <= 0 {
		return 0, n
	}
	visible := (height - tabFrameFixedRows + gap) / rowsPer
	if visible < 0 {
		visible = 0
	}
	if visible >= n {
		return 0, n
	}
	// Keep the cursor inside the window.
	top := cursor - visible/2
	if top < 0 {
		top = 0
	}
	if top+visible > n {
		top = n - visible
	}
	return top, top + visible
}

// tabFooter is the shortcut line glued to the bottom of every frame: Esc closes the whole program,
// and that is the only shortcut it advertises.
const tabFooter = "Esc to cancel"

// folderEmptyMessage is the New tab's empty state, reached only when `--omit-current-folder` drops the
// row a failed candidate fetch's tab would otherwise have held. It REPLACES the row block rather than
// adding to it, so an empty tab keeps the frame's shape (and its footer) instead of reading as broken.
// The Reconnect tab has no such line: its count in the tab bar already says it is empty.
const folderEmptyMessage = "no repositories found"

// lineKind is what an assembled frame line IS, and frameLine one line: its rendered text and what a
// pointer landing on it hits. The frame is assembled ONCE as these and both rendered and hit-tested
// from that one assembly, so the row a click resolves to and the row the operator sees cannot drift
// apart.
//
// A line's index in the assembly IS its terminal row: the frame is painted from the top of the
// alternate screen, padded to the viewport height, and when it would overrun its LEADING lines are
// dropped — so a dropped line takes its hit target off screen with it. Nothing wraps either: Bubble
// Tea renders the view unwrapped, truncating a too-wide line rather than folding it onto a second
// row, so one frame line is one terminal row at any width.
type lineKind int

const (
	lineInert  lineKind = iota // blank lines, the scroll indicators, the filler, the footer, the New tab's empty state
	lineRow                    // a row of the SELECTED tab: a New row's one line, or either of a session row's two
	lineTabBar                 // the tab bar, whose label CELLS are resolved by column (tabAt)
)

type frameLine struct {
	text string
	kind lineKind
	row  int // lineRow only: the index into the selected tab's rows
}

// hitKind is what a pointer position landed on and hit what it resolved to. ONE resolver answers
// both the click and the hover (hitTest), so the chevron can never mark a row a click would miss.
type hitKind int

const (
	hitNone hitKind = iota
	hitRow
	hitTab
)

type hit struct {
	kind hitKind
	row  int     // hitRow: the index into the selected tab's rows
	tab  tabKind // hitTab: the tab whose label cell holds the column
}

// hitTest resolves a terminal position against the frame ON SCREEN — the same assembly View renders,
// derived from the model as it stands, so a click after a wheel scroll or a tab switch lands on what
// the operator is looking at.
//
// A row's target is its WHOLE line, edge to edge: Y alone picks the row and X is read on the tab bar
// only. A Y past the last assembled line hits nothing, which is what an unsized (height 0) frame
// leaves below itself; so does a NEGATIVE Y, which is how resolveHover asks about a pointer that has
// never reported a position.
func (m tabApp) hitTest(x, y int) hit {
	lines := m.frame()
	if y < 0 || y >= len(lines) {
		return hit{}
	}
	switch line := lines[y]; line.kind {
	case lineRow:
		return hit{kind: hitRow, row: line.row}
	case lineTabBar:
		if t, ok := m.tabAt(x); ok {
			return hit{kind: hitTab, tab: t}
		}
	}
	return hit{}
}

// frame assembles the selected tab's frame, glued at both edges: what View renders and what hitTest
// resolves against.
func (m tabApp) frame() []frameLine {
	rows, scrollUp, scrollDown := m.rowBlock()

	lines := make([]frameLine, 0, len(rows)+tabFrameFixedRows)
	lines = append(lines, frameLine{text: ""}, frameLine{text: m.tabBar(), kind: lineTabBar}, frameLine{text: ""})
	if scrollUp {
		lines = append(lines, frameLine{text: m.styles.scroll.Render("↑")})
	}
	lines = append(lines, rows...)
	if scrollDown {
		lines = append(lines, frameLine{text: m.styles.scroll.Render("↓")})
	}

	// Pad until the footer lands on the viewport's last line. At least one filler line always
	// separates the rows from the footer; a known height turns "at least one" into "exactly as many
	// as it takes". A height of 0 has no bottom edge to glue to, so it keeps the single line.
	filler := 1
	if want := m.height - len(lines) - 1; want > filler {
		filler = want
	}
	for i := 0; i < filler; i++ {
		lines = append(lines, frameLine{text: ""})
	}
	lines = append(lines, frameLine{text: m.styles.meta.Render(tabFooter)})

	// tabWindow already sized the row block against the height, so this only bites below the frame's
	// real floor: the assembly never costs fewer than five lines — the three glued top lines, one
	// filler and the footer — plus one for each scroll indicator that renders, reaching the reserved
	// tabFrameFixedRows only when both show.
	//
	// That floor is a property of the frame ASSEMBLED, so the drop can fire only with an EMPTY row
	// block: tabWindow hands back a row only once the height covers tabFrameFixedRows PLUS that row's
	// cost, which is always more than the floor the drop needs. The per-tab row costs therefore never
	// reach this arithmetic — the biting height is keyed on the indicator count alone (h<=4, h<=5,
	// h<=6 for zero, one and two indicators), identical on both tabs and always below
	// tabFrameFixedRows. The New tab's empty state costs one line in that block and no indicator, so it
	// bites one row higher (h<=5), still below the reservation.
	//
	// It drops LEADING lines, so the footer — the line the operator needs, and the one an alternate
	// screen would otherwise silently eat — always survives. The tab bar is what goes with them, and
	// it takes its own hit target along.
	if m.height > 0 && len(lines) > m.height {
		lines = lines[len(lines)-m.height:]
	}
	return lines
}

// View renders the assembled frame into an ALTERNATE-SCREEN view: the alt screen is a property of
// what the model renders rather than a program option, so the model — not the RunPicker seam — is
// what asserts D163's "the picker takes the whole screen for its lifetime and leaves the operator's
// scrollback untouched". Bubble Tea restores the main screen buffer on quit, so applyOutcome execs
// `tmux attach` on a clean tty.
//
// Mouse reporting rides the same view, UNCONDITIONALLY — no flag, no config key, no environment
// escape hatch — and in ALL-MOTION mode: that reports bare pointer movement, where cell motion
// reports motion only while a button is held. Its cost is that the terminal no longer handles
// drag-select natively inside the picker (Shift held is what copies text out of it), which is an
// accepted cost and not to be mitigated. Bubble Tea's renderer turns the mode off when the program
// closes (cursed_renderer.go:181-187), on the same tty restore the alt screen leaves on.
func (m tabApp) View() tea.View {
	lines := m.frame()
	texts := make([]string, 0, len(lines))
	for _, line := range lines {
		texts = append(texts, line.text)
	}

	v := tea.NewView(strings.Join(texts, "\n"))
	v.AltScreen = true
	v.MouseMode = tea.MouseModeAllMotion
	return v
}

// rowBlock renders the selected tab's windowed row block as TAGGED lines — each carrying the row it
// belongs to — and reports whether rows are hidden above and below it (the two scroll indicators'
// conditions). Both of a session row's lines are that row; the blank separator between two of them
// belongs to neither, and neither does the New tab's empty state, which stands where rows would be
// without being one.
func (m tabApp) rowBlock() ([]frameLine, bool, bool) {
	if m.tab == tabNew {
		n := len(m.folders)
		if n == 0 {
			return []frameLine{{text: chevronBlank + m.styles.meta.Render(folderEmptyMessage)}}, false, false
		}
		top, bottom := tabWindow(n, m.folderCursor, m.height, folderRowsPer, folderRowGap)
		rows := make([]frameLine, 0, bottom-top)
		for i := top; i < bottom; i++ {
			rows = append(rows, frameLine{text: m.renderFolderRow(i), kind: lineRow, row: i})
		}
		return rows, top > 0, bottom < n
	}

	n := len(m.sessions)
	top, bottom := tabWindow(n, m.sessionCursor, m.height, sessionRowsPer, sessionRowGap)
	var rows []frameLine
	for i := top; i < bottom; i++ {
		if i > top {
			rows = append(rows, frameLine{text: ""}) // a blank separator BETWEEN rows, never around the block
		}
		for _, line := range m.renderSessionRow(i) {
			rows = append(rows, frameLine{text: line, kind: lineRow, row: i})
		}
	}
	return rows, top > 0, bottom < n
}

// chevronRow is the row the chevron marks: the HOVERED row while the pointer is over one, the cursor
// row otherwise. The chevron and the keyboard highlight are therefore no longer the same row — the
// pointer moves the chevron, and NOTHING moves the accent title off the cursor row — which is what
// tells the operator, before committing, which whole-line target a click would activate.
func (m tabApp) chevronRow() int {
	if m.hovering {
		return m.hoverRow
	}
	return m.cursor()
}

// renderTitle renders a row's title line: the chevron on the chevron row and a chevron-width indent
// on every other, so the titles stay in column whichever row carries it. The chevron takes the
// LINE'S OWN colour, which is the row's title style — the accent on the cursor row, the
// terminal-default bold elsewhere — because it is rendered inside that style rather than beside it.
func (m tabApp) renderTitle(i, cursor int, text string) string {
	style := m.styles.unselectedTitle
	if i == cursor {
		style = m.styles.selectedTitle
	}
	if i == m.chevronRow() {
		return style.Render(chevron + text)
	}
	return chevronBlank + style.Render(text)
}

// renderFolderRow renders New-tab row i as its ONE display line (folderRowsPer): a bold title, the
// accent on the cursor row and the chevron on whichever row the pointer or the cursor marks.
func (m tabApp) renderFolderRow(i int) string {
	return m.renderTitle(i, m.folderCursor, m.folders[i].display)
}

// renderSessionRow renders Reconnect-tab row i as its TWO display lines (sessionRowsPer): a bold
// title over a muted ` · `-joined metadata line of the relative last activity and the row's cwd
// (rendered relative-under-/work; the stored cwd keeps its absolute form). The relative time is
// measured against the program's injected `now`, never the clock.
func (m tabApp) renderSessionRow(i int) []string {
	r := m.sessions[i]
	meta := strings.Join([]string{humanize(r.lastActivityAt, m.now), displayCwd(r.cwd)}, " · ")
	return []string{
		m.renderTitle(i, m.sessionCursor, r.title),
		chevronBlank + m.styles.meta.Render(meta),
	}
}

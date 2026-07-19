package sessioncli

import (
	"fmt"
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// sessionApp is the ONE Bubble Tea program behind `kc session`'s interactive views (D163). It runs
// in the terminal's alternate screen (the RunPicker seam, seams.go): the program takes the whole
// screen for its lifetime and Bubble Tea restores the main screen buffer on quit, so the operator's
// scrollback is left as it was, with no picker frames behind it.
//
// One program owns the whole interaction and ROUTES between two views — the session view and the
// launch-folder view — so "Start new session" swaps the view IN PLACE instead of quitting and
// running a second program whose frame stacks below the first. It can also START on either view:
// the reconnect arm starts on the session view, while the create paths that have no session list
// (the bare-`session` 0-branch and `session create`) start directly on the folder view.
//
// The viewport height lives HERE, not in the views. tea.WindowSizeMsg arrives once at program start
// (and on SIGWINCH), never on a view transition, so a per-view height would still be 0 — "no size
// known", which shows every row — on the folder view reached by the transition, and an unbounded
// frame in an alternate screen LOSES its overflow rows rather than scrolling them: there is no
// scrollback to hold them. One height, owned by the program, crosses the transition by construction.
//
// The app DECIDES; it never acts. It records an outcome and quits, and the CALLER performs every
// effect the outcome implies once the terminal is restored (applyOutcome, cli.go): the localhost
// Start / open-existing calls, the tmux attach exec, and every stderr write. That is load-bearing
// here — the attach execs, replacing the process image, so it must run on a clean, non-alt-screen
// tty — and it is why a warning raised inside the program is carried OUT in the outcome rather than
// written to stderr, which would corrupt the live frame.
//
// The app makes exactly ONE external call itself: the read-only launch-folder candidate fetch
// (fetchCwds, a localhost GET issued as a tea.Cmd on the view transition). Its result is a frame —
// it starts nothing, opens nothing, and writes nothing to the terminal — so it is not something the
// deferral protects against and it deliberately runs inside the program, where the operator can see
// it working.
type sessionApp struct {
	view     viewKind
	sessions sessionView
	folders  folderView

	// fetchCwds fetches the launch-folder candidates as a tea.Cmd on the session -> folder
	// transition (Deps.Client.Cwds in production). pwd / launchCwd / launchCwdSet are the create
	// funnel's inputs that transition needs; a program STARTING on the folder view carries none of
	// them, because its candidates are already resolved. launchCwd is the `--cwd` value ALREADY
	// resolved against the caller's pwd (Deps.resolvedLaunchCwd, set in newSessionApp), so this
	// in-program create and the pre-program one force the identical directory.
	fetchCwds    func() ([]string, error)
	pwd          string
	launchCwd    string
	launchCwdSet bool

	// height is the viewport row count, from tea.WindowSizeMsg. 0 means the program has no size:
	// either it has not landed yet (Bubble Tea registers its resize handler AFTER writing the first
	// frame, so the first View() is always unsized) or it never will, because Bubble Tea only
	// queries and reports the size when its OUTPUT is a terminal (its checkResize bails on a nil
	// ttyOutput) while the picker gates on STDIN being one — `kc session > file` is exactly that
	// case, permanently. With no known viewport there is nothing to fit a frame to, so a height-0
	// frame renders every row unbounded; see window().
	height  int
	outcome outcome
	styles  styleSet
}

// viewKind is which view the program is currently showing.
type viewKind int

const (
	viewSessions viewKind = iota // the reconnect/session list (D082/D103)
	viewFolders                  // the launch-folder list (D104)
)

// outcomeKind is the decision the program quit with. The caller switches on it and performs the
// effect (applyOutcome, cli.go); nothing else may.
type outcomeKind int

const (
	// outcomeExit closes doing nothing: the synthetic Exit row, or Esc/Ctrl+C on the session view
	// (the operator declined to pick a session).
	outcomeExit outcomeKind = iota
	// outcomeCancel cancels a create: Esc/Ctrl+C on the launch-folder view. It stays DISTINCT from
	// outcomeExit even though both close with exit 0 and no effect, because it is the outcome that
	// must never reach a Start — a cancel that silently starts a session is the worst failure this
	// program can produce. Only outcomeCreate carries a cwd to start in, so it cannot.
	outcomeCancel
	// outcomeOpen opens the named existing session.
	outcomeOpen
	// outcomeCreate creates a fresh session in cwd.
	outcomeCreate
)

// outcome is what the program decided, carried out to the caller so every effect runs on a restored
// terminal: the action, its target, and any warning the program raised while it was running (which
// the caller prints to stderr only AFTER the restore).
type outcome struct {
	kind    outcomeKind
	name    string // outcomeOpen: the tmux session name to open
	cwd     string // outcomeCreate: the resolved launch cwd
	warning string // a deferred stderr line, printed by the caller after the terminal is restored
}

// newSessionApp builds the program STARTING on the session view — the reconnect picker's arm. It
// carries the full list + pwd + attached set (so Ctrl+A rebuilds the rows with no new localhost
// call) and the create funnel's inputs, so "Start new session" can route to the folder view in
// place.
func newSessionApp(d Deps, resp contracts.SessionListResponse, attached map[string]bool) sessionApp {
	return sessionApp{
		view:         viewSessions,
		sessions:     newSessionView(resp, d.Pwd, attached, time.Now()),
		fetchCwds:    d.Client.Cwds,
		pwd:          d.Pwd,
		launchCwd:    d.resolvedLaunchCwd(),
		launchCwdSet: d.LaunchCwdSet,
		styles:       newStyleSet(),
	}
}

// newFolderApp builds the program STARTING on the launch-folder view — the create paths with no
// session list to route from. Its candidates are already resolved: the create funnel's fallbacks
// (--cwd / fetch error / no candidates / no TTY) all run BEFORE the program (createSession, cli.go),
// so a create that needs no folder view never enters the alternate screen and never flashes an empty
// one. The view therefore starts loaded, never on the loading frame.
func newFolderApp(entries []folderEntry, cursor int) sessionApp {
	return sessionApp{
		view:    viewFolders,
		folders: folderView{entries: entries, cursor: cursor},
		styles:  newStyleSet(),
	}
}

func (m sessionApp) Init() tea.Cmd { return nil }

// Update is the Elm loop: the size message records the viewport height for BOTH views, the keymap is
// shared by both views, and cwdsMsg lands the launch-folder candidate fetch.
func (m sessionApp) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.height = msg.Height
		return m, nil
	case cwdsMsg:
		return m.onCwds(msg)
	case tea.KeyMsg:
		return m.onKey(msg)
	}
	return m, nil
}

// onKey is the shared keymap: up/k and down/j move the clamped cursor in BOTH views, Enter chooses,
// Esc/Ctrl+C closes (meaning something different per view — see cancel), and Ctrl+A toggles the
// session view's scope. A folder list has no all-folders view to toggle, so it ignores Ctrl+A.
func (m sessionApp) onKey(msg tea.KeyMsg) (tea.Model, tea.Cmd) {
	switch msg.String() {
	case "up", "k":
		return m.move(-1), nil
	case "down", "j":
		return m.move(1), nil
	case "ctrl+a":
		if m.view == viewSessions {
			m.sessions = m.sessions.toggleAllFolders()
		}
		return m, nil
	case "enter":
		return m.choose()
	case "esc", "ctrl+c":
		return m.cancel()
	}
	return m, nil
}

// move steps the current view's cursor by delta, clamped into its row list. A folder view whose
// candidates are still in flight has no rows to move over.
func (m sessionApp) move(delta int) sessionApp {
	if m.view == viewFolders {
		if !m.folders.loading {
			m.folders.cursor = clampCursor(m.folders.cursor+delta, len(m.folders.entries))
		}
		return m
	}
	m.sessions.cursor = clampCursor(m.sessions.cursor+delta, len(m.sessions.entries))
	return m
}

// clampCursor clamps i into [0, n-1] (0 for an empty list).
func clampCursor(i, n int) int {
	if i < 0 || n == 0 {
		return 0
	}
	if i >= n {
		return n - 1
	}
	return i
}

// choose is Enter: it turns the highlighted row into an outcome and quits — except on the session
// view's "Start new session" row, which routes to the folder view instead of ending the program.
func (m sessionApp) choose() (tea.Model, tea.Cmd) {
	if m.view == viewFolders {
		if m.folders.loading {
			return m, nil // the candidates have not landed; there is nothing to choose yet
		}
		return m.finish(outcome{kind: outcomeCreate, cwd: m.folders.entries[m.folders.cursor].launchCwd})
	}
	e := m.sessions.entries[m.sessions.cursor]
	switch e.action {
	case actionExit:
		return m.finish(outcome{kind: outcomeExit})
	case actionStartnew:
		return m.startNew()
	default: // actionAttach
		return m.finish(outcome{kind: outcomeOpen, name: e.target})
	}
}

// startNew routes "Start new session" to the launch-folder view IN PLACE: the same program swaps
// views, so no second frame is appended below the session list. It mirrors the create funnel's order
// (createSession, cli.go) for the checks that can still apply here — --cwd forces the launch cwd and
// skips the view entirely, otherwise the candidates are fetched. The funnel's other checks cannot
// fire on this path: the session view only exists on a TTY, and the fetch's error/empty fallbacks
// belong where it lands (onCwds).
func (m sessionApp) startNew() (tea.Model, tea.Cmd) {
	if m.launchCwdSet {
		return m.finish(outcome{kind: outcomeCreate, cwd: m.launchCwd})
	}
	m.view = viewFolders
	m.folders = folderView{loading: true}
	fetch := m.fetchCwds
	return m, func() tea.Msg {
		cands, err := fetch()
		return cwdsMsg{cands: cands, err: err}
	}
}

// cwdsMsg carries the launch-folder candidate fetch's result back into the program.
type cwdsMsg struct {
	cands []string
	err   error
}

// onCwds lands the fetch, keeping the create funnel's fallbacks (D104) — with their stderr warnings
// DEFERRED into the outcome, because a stderr write while the alt-screen program is running corrupts
// the frame:
//   - a fetch error -> create in the pwd, carrying a visible warning out (never hard-fail a create);
//   - no candidates -> create in the pwd (no dead-end view);
//   - otherwise -> show the rows, with the current folder pre-highlighted where it is a candidate.
func (m sessionApp) onCwds(msg cwdsMsg) (tea.Model, tea.Cmd) {
	if msg.err != nil {
		return m.finish(outcome{
			kind:    outcomeCreate,
			cwd:     m.pwd,
			warning: fmt.Sprintf("warning: could not fetch launch-folder candidates: %v", msg.err),
		})
	}
	if len(msg.cands) == 0 {
		return m.finish(outcome{kind: outcomeCreate, cwd: m.pwd})
	}
	entries, cursor := buildFolderEntries(msg.cands, m.pwd)
	m.folders = folderView{entries: entries, cursor: cursor}
	return m, nil
}

// cancel is Esc / Ctrl+C. The two views mean DIFFERENT things by it and the outcome keeps them
// apart: on the session view the operator declined to pick (close, attach nothing); on the folder
// view the operator cancelled a create (close, start nothing) — including the folder view reached
// VIA "Start new session", where Esc abandons the create rather than stepping back to the session
// list. That is the pre-rework behaviour of the separate folder picker, and it is what the operator
// already expects from this key.
func (m sessionApp) cancel() (tea.Model, tea.Cmd) {
	if m.view == viewFolders {
		return m.finish(outcome{kind: outcomeCancel})
	}
	return m.finish(outcome{kind: outcomeExit})
}

// finish records the decision and quits. The effect it implies runs in the caller, after the program
// has returned and restored the terminal.
func (m sessionApp) finish(o outcome) (tea.Model, tea.Cmd) {
	m.outcome = o
	return m, tea.Quit
}

// --- the frame ---
//
// Both views render the SAME shape, assembled in ONE place, so their scroll budgets are derived from
// the frame that is actually rendered instead of hand-carried constants that drift from it (#146):
//
//	[↑]      only when rows are hidden above
//	rows…    the windowed row block
//	[↓]      only when rows are hidden below
//	footer   always the closing line
//
// There is no padding row above or below it: the first row is the frame's first line and the footer
// is its last.

// frameFixedRows is the frame's non-row cost: the two scroll indicators plus the footer. The budget
// reserves both indicators unconditionally — whether they actually appear depends on the very window
// the budget is computing, so reserving them is what keeps the arithmetic non-circular.
//
// That is a DELIBERATE over-reservation, and its price is stated rather than discovered: the frame is
// one row conservative whenever only one indicator shows, so the session view shows zero rows at
// heights 3-4 and the folder view at height 3, even though one row plus the footer would fit with the
// cursor at the top. Solving it exactly needs a fixed point (assume both indicators, re-expand once
// the window proves one is unneeded, re-check) to win one row on terminals under five rows tall. Not
// worth the circularity. The requirement CT-19 asks for — the frame fits and the footer is visible —
// holds either way, and window()'s tests pin these edges.
const frameFixedRows = 3

// The per-row cost of each view, matching what its renderEntry actually emits. A session row is two
// lines (title + metadata) and a blank separator sits BETWEEN rows, so v rows cost 3v-1 lines; a
// folder row is one line with no separator, so v rows cost v. (A synthetic session row renders a
// single line, which only ever makes the frame shorter than its budget.)
const (
	sessionRowsPer = 3
	sessionRowGap  = 1
	folderRowsPer  = 1
	folderRowGap   = 0
)

// window returns the [top, bottom) row slice a frame shows for n rows at the given cursor and
// viewport height. rowsPer is what ONE row costs and gap what only appears BETWEEN rows, so the row
// block costs rowsPer*v - gap and the budget solves rowsPer*v - gap + frameFixedRows <= height for v.
//
// A height of 0 is "no viewport known" (see sessionApp.height) and shows every row: there is no bound
// to fit, and rendering nothing instead would blank the picker for good on an output Bubble Tea never
// sizes. Inside an alternate screen that frame can overflow — it is the one frame that may, and the
// only honest option. It is also transient wherever a size is ever coming: Bubble Tea's renderer
// buffers a frame at a time and REPLACES the buffer on each write, so the sized re-render normally
// lands before the first flush tick.
//
// A viewport too small for even one row yields an EMPTY window rather than forcing a row on screen:
// inside an alternate screen there is no scrollback, so a frame taller than the viewport loses its
// overflow rows — the footer among them — instead of scrolling them.
func window(n, cursor, height, rowsPer, gap int) (int, int) {
	if height <= 0 {
		return 0, n
	}
	visible := (height - frameFixedRows + gap) / rowsPer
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

// View renders the current view's frame.
func (m sessionApp) View() string {
	if m.view == viewFolders {
		return m.folderFrame()
	}
	return m.sessionFrame()
}

// sessionFrame renders the session view: the windowed session rows under the scroll indicators, with
// the Ctrl+A hint as the closing footer.
func (m sessionApp) sessionFrame() string {
	n := len(m.sessions.entries)
	top, bottom := window(n, m.sessions.cursor, m.height, sessionRowsPer, sessionRowGap)

	var rows []string
	for i := top; i < bottom; i++ {
		if i > top {
			rows = append(rows, "") // a blank separator BETWEEN rows, never around the block
		}
		rows = append(rows, m.sessions.renderEntry(i, m.styles)...)
	}
	return m.frame(rows, top > 0, bottom < n, m.sessions.footer())
}

// folderFrame renders the launch-folder view: the windowed folder rows under the cancel footer — or,
// while the candidate fetch is in flight, a single loading row under that same footer, since Esc
// cancels the create at any point, the fetch included.
func (m sessionApp) folderFrame() string {
	if m.folders.loading {
		return m.frame([]string{m.styles.meta.Render(folderLoadingLabel)}, false, false, folderFooter)
	}

	n := len(m.folders.entries)
	top, bottom := window(n, m.folders.cursor, m.height, folderRowsPer, folderRowGap)

	var rows []string
	for i := top; i < bottom; i++ {
		rows = append(rows, m.folders.renderEntry(i, m.styles)...)
	}
	return m.frame(rows, top > 0, bottom < n, folderFooter)
}

// frame assembles the shared shape and clamps it to the viewport. window() already sizes the row
// block against the height, so the clamp only bites where the fixed rows alone do not fit (a
// terminal under three rows tall): it drops LEADING lines, so the footer — the row the operator needs
// and the one an alternate screen would otherwise silently eat — always survives.
func (m sessionApp) frame(rows []string, scrollUp, scrollDown bool, footer string) string {
	lines := make([]string, 0, len(rows)+frameFixedRows)
	if scrollUp {
		lines = append(lines, m.styles.scroll.Render("↑"))
	}
	lines = append(lines, rows...)
	if scrollDown {
		lines = append(lines, m.styles.scroll.Render("↓"))
	}
	lines = append(lines, m.styles.meta.Render(footer))

	if m.height > 0 && len(lines) > m.height {
		lines = lines[len(lines)-m.height:]
	}
	return strings.Join(lines, "\n")
}

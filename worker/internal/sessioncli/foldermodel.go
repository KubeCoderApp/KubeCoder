package sessioncli

import (
	"fmt"
	"strings"

	tea "github.com/charmbracelet/bubbletea"

	"github.com/pvginkel/KubeCoder/worker/internal/workpath"
)

// folderEntry is one selectable folder row in the launch-folder picker (slice 050, D104):
//   - display is the /work-relative label rendered in the picker (a candidate string verbatim, or
//     "Current folder (<display-pwd>)" for the synthetic current-folder row);
//   - launchCwd is the value sent VERBATIM to Client.Start — a discovered candidate's own
//     /work-relative string (round-trips through ResolveLaunchCwd, re-rooted onto /work), or the
//     ABSOLUTE pwd for the current-folder row (so the recorded cwd matches future pwd filters, D082);
//   - isCurrent marks the synthetic current-folder row (the one the build helper never pre-highlights).
type folderEntry struct {
	display   string
	launchCwd string
	isCurrent bool
}

// buildFolderEntries turns the discovered candidates (in discovery order, primary repo first) into
// the picker rows and returns the initial cursor (the pre-highlight index, WK-02/03/04):
//   - each candidate becomes a row whose launchCwd IS the candidate string (display-space label);
//   - if workpath.Display(pwd) equals a candidate (the calling cwd is a candidate), pre-highlight
//     that row — a single Enter launches in the current folder (WK-03) — and append NO synthetic row;
//   - otherwise append an unhighlighted "Current folder (<display-pwd>)" row launching the ABSOLUTE
//     pwd (WK-04, Q5), with the cursor starting on the FIRST candidate (index 0), never this row.
//
// It is only reached with >=1 candidate (the funnel short-circuits an empty list to a pwd create
// before building the picker), so cursor 0 is always a real candidate.
func buildFolderEntries(cands []string, pwd string) ([]folderEntry, int) {
	displayPwd := workpath.Display(pwd)

	entries := make([]folderEntry, 0, len(cands)+1)
	matchIdx := -1
	for i, c := range cands {
		entries = append(entries, folderEntry{display: c, launchCwd: c, isCurrent: false})
		if c == displayPwd {
			matchIdx = i
		}
	}
	if matchIdx >= 0 {
		return entries, matchIdx
	}

	// The calling cwd is not a candidate: offer it as an unhighlighted current-folder row launching
	// the absolute pwd, with the cursor on the first discovered candidate.
	entries = append(entries, folderEntry{
		display:   fmt.Sprintf("Current folder (%s)", displayPwd),
		launchCwd: pwd,
		isCurrent: true,
	})
	return entries, 0
}

// folderModel is the small Bubble Tea model behind the launch-folder picker — a single-line analogue
// of pickerModel reusing the same styleSet/chevron render, but with NO Ctrl+A toggle and no two-line
// session metadata (folders are flat). It owns the cursor + the chosen/quit decision; the runner
// returns the final model and createSession acts on chosen/quit. The model holds no external effects —
// the create happens AFTER the program quits and restores the terminal.
type folderModel struct {
	entries []folderEntry
	cursor  int
	chosen  *folderEntry // set on Enter
	quit    bool         // set on Esc / ctrl+c (cancel the create)
	height  int          // viewport rows (from tea.WindowSizeMsg); 0 => unbounded
	styles  styleSet
}

// newFolderModel builds the model from the rows with the given pre-highlight cursor (WK-03) and the
// production styles.
func newFolderModel(entries []folderEntry, cursor int) folderModel {
	return folderModel{
		entries: entries,
		cursor:  cursor,
		styles:  newStyleSet(),
	}
}

func (m folderModel) Init() tea.Cmd { return nil }

// Update is the Elm loop: arrow/vim keys move the clamped cursor, Enter chooses the cursor entry and
// quits, Esc / ctrl+c cancels (quit without choosing), WindowSizeMsg records the viewport height.
// There is no Ctrl+A (a folder list has no all-folders view to toggle).
func (m folderModel) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.height = msg.Height
		return m, nil
	case tea.KeyMsg:
		switch msg.String() {
		case "up", "k":
			if m.cursor > 0 {
				m.cursor--
			}
			return m, nil
		case "down", "j":
			if m.cursor < len(m.entries)-1 {
				m.cursor++
			}
			return m, nil
		case "enter":
			e := m.entries[m.cursor]
			m.chosen = &e
			return m, tea.Quit
		case "esc", "ctrl+c":
			m.quit = true
			return m, tea.Quit
		}
	}
	return m, nil
}

// View renders each folderEntry single-line with the accent chevron on the selected row and a single
// dim footer surfacing the cancel key (Q3). Scroll indicators appear on overflow. Each render returns
// an independent full frame (Bubble Tea diffs and repaints in place).
func (m folderModel) View() string {
	var b strings.Builder

	b.WriteString("\n") // top pad: the unconditional first line of the frame (WK-05), above the ↑

	top, bottom := m.window()
	if top > 0 {
		b.WriteString(m.styles.scroll.Render("↑"))
		b.WriteString("\n")
	}
	for i := top; i < bottom; i++ {
		b.WriteString(m.renderEntry(i))
		b.WriteString("\n")
	}
	if bottom < len(m.entries) {
		b.WriteString(m.styles.scroll.Render("↓"))
		b.WriteString("\n")
	}
	b.WriteString(m.styles.meta.Render(m.footer()))
	b.WriteString("\n")
	b.WriteString("\n") // bottom pad: a trailing blank line after the footer (WK-05)
	return b.String()
}

// footer is the one-line cancel hint surfacing the cancel key (Q3 — the list is exactly the
// candidates plus the optional current-folder row, so there is no synthetic Exit row to lean on).
func (m folderModel) footer() string {
	return "esc · cancel"
}

// renderEntry renders a single folder row: a bold title with the accent chevron on the selected row;
// an unselected row indents by the chevron width so titles align.
func (m folderModel) renderEntry(i int) string {
	e := m.entries[i]
	if i == m.cursor {
		return m.styles.selectedTitle.Render(chevron + e.display)
	}
	return chevronBlank + m.styles.unselectedTitle.Render(e.display)
}

// window returns the [top, bottom) slice of entries to render given the cursor + viewport height.
// Each folder row is one display line; height 0 (no WindowSizeMsg) shows all.
func (m folderModel) window() (int, int) {
	n := len(m.entries)
	if m.height <= 0 {
		return 0, n
	}
	// Budget one row per entry, reserving rows for the two scroll indicators + the footer + the
	// top/bottom frame padding (WK-05: two extra fixed rows). Always show at least one entry.
	visible := m.height - 5
	if visible < 1 {
		visible = 1
	}
	if visible >= n {
		return 0, n
	}
	top := m.cursor - visible/2
	if top < 0 {
		top = 0
	}
	if top+visible > n {
		top = n - visible
	}
	return top, top + visible
}

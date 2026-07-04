package sessioncli

import (
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/lipgloss"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// chevron is the selected-row marker; unselected rows indent by the same visible width so titles
// line up. The chevron rune + trailing space is two display cells wide.
const (
	chevron      = "❯ "
	chevronBlank = "  "
)

// styleSet holds the Lipgloss styles the picker renders with, built once. Colors are adaptive
// (light/dark) per WK-05: accent for the selected title + chevron, muted for the metadata line.
// Unselected titles use the terminal default fg (no color set), only bold.
type styleSet struct {
	selectedTitle   lipgloss.Style // bold + accent (selected row title + chevron)
	unselectedTitle lipgloss.Style // bold, terminal default fg
	meta            lipgloss.Style // muted metadata line
	scroll          lipgloss.Style // muted scroll indicators
}

func newStyleSet() styleSet {
	accent := lipgloss.AdaptiveColor{Light: "#5769f7", Dark: "#b1b9f9"}
	muted := lipgloss.AdaptiveColor{Light: "#666666", Dark: "#999999"}
	return styleSet{
		selectedTitle:   lipgloss.NewStyle().Bold(true).Foreground(accent),
		unselectedTitle: lipgloss.NewStyle().Bold(true),
		meta:            lipgloss.NewStyle().Foreground(muted),
		scroll:          lipgloss.NewStyle().Foreground(muted),
	}
}

// pickerModel is the Bubble Tea model behind the interactive picker. It owns the cursor + the
// chosen/quit decision; the runner returns the final model and Reconnect acts on chosen/quit.
// The model holds no external effects — every action (attach / start) happens AFTER the program
// quits and restores the terminal (so the attach exec runs on a clean tty).
//
// It also holds the full session list (resp) + the calling pwd + the allFolders toggle so Ctrl+A can
// rebuild the entries between the cwd-scoped (default) and all-folders views (WK-14) without a new
// localhost call.
type pickerModel struct {
	resp       contracts.SessionListResponse // the full list, for the Ctrl+A rebuild
	pwd        string                        // the cwd-scope filter
	allFolders bool                          // false: cwd-scoped (default); true: all folders (Ctrl+A)
	entries    []entry
	cursor     int
	chosen     *entry // set on Enter
	quit       bool   // set on Esc / ctrl+c (exit without attaching)
	height     int    // viewport rows (from tea.WindowSizeMsg); 0 => unbounded
	styles     styleSet
	now        time.Time // reference instant for the humanizer (injected; defaults to time.Now)
}

// newPickerModel builds the model from the full list scoped to pwd, with the first entry pre-selected
// and the production styles. Ctrl+A later toggles to the all-folders view.
func newPickerModel(resp contracts.SessionListResponse, pwd string) pickerModel {
	return pickerModel{
		resp:    resp,
		pwd:     pwd,
		entries: buildEntries(resp, pwd),
		cursor:  0,
		styles:  newStyleSet(),
		now:     time.Now(),
	}
}

func (m pickerModel) Init() tea.Cmd { return nil }

// Update is the Elm loop: arrow/vim keys move the clamped cursor, Enter chooses the cursor entry
// and quits, Esc / ctrl+c quits without choosing, WindowSizeMsg records the viewport height.
func (m pickerModel) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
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
		case "ctrl+a":
			// Toggle the cwd-scoped (default) <-> all-folders view (WK-14) and rebuild the entries,
			// clamping the cursor into the (possibly shorter/longer) new list. Render is unchanged.
			m.allFolders = !m.allFolders
			if m.allFolders {
				m.entries = buildAllFolderEntries(m.resp)
			} else {
				m.entries = buildEntries(m.resp, m.pwd)
			}
			if m.cursor >= len(m.entries) {
				m.cursor = len(m.entries) - 1
			}
			if m.cursor < 0 {
				m.cursor = 0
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

// View renders the two-line entries (Claude resume-session style) for the visible window, with
// scroll indicators on overflow. Each render returns an independent full frame (Bubble Tea's
// renderer diffs and repaints in place — never appended). The frame carries a leading and a
// trailing blank line (WK-05/#120) so the screen has breathing room above/below the content.
func (m pickerModel) View() string {
	var b strings.Builder
	b.WriteString("\n")

	top, bottom := m.window()
	if top > 0 {
		b.WriteString(m.styles.scroll.Render("↑"))
		b.WriteString("\n")
	}
	for i := top; i < bottom; i++ {
		if i > top {
			b.WriteString("\n") // blank line between entries
		}
		b.WriteString(m.renderEntry(i))
		b.WriteString("\n")
	}
	if bottom < len(m.entries) {
		b.WriteString(m.styles.scroll.Render("↓"))
		b.WriteString("\n")
	}
	// A single dim footer surfaces the Ctrl+A all-folders toggle (otherwise invisible, WK-14) and
	// its current state. It reuses the muted metadata style and is the only footer line.
	b.WriteString(m.styles.meta.Render(m.footer()))
	b.WriteString("\n")
	b.WriteString("\n")
	return b.String()
}

// footer is the one-line Ctrl+A toggle hint: it advertises the key and the action it WOULD take from
// the current state — "all folders" while cwd-scoped, "this folder only" while expanded.
func (m pickerModel) footer() string {
	if m.allFolders {
		return "ctrl+a · this folder only"
	}
	return "ctrl+a · all folders"
}

// renderEntry renders a single entry: a session is two lines (bold title + muted ` · `-joined
// metadata), a synthetic row is a single bold line. The selected row carries the accent chevron;
// an unselected row indents by the chevron width so titles align.
func (m pickerModel) renderEntry(i int) string {
	e := m.entries[i]
	selected := i == m.cursor

	var b strings.Builder
	if selected {
		b.WriteString(m.styles.selectedTitle.Render(chevron + e.title()))
	} else {
		b.WriteString(chevronBlank + m.styles.unselectedTitle.Render(e.title()))
	}
	if !e.isSynthetic {
		b.WriteString("\n")
		// cwd is rendered relative-under-/work (WK-12); the stored cwd keeps the absolute form.
		meta := strings.Join([]string{humanize(e.lastActivityAt, m.now), displayCwd(e.cwd)}, " · ")
		b.WriteString(chevronBlank + m.styles.meta.Render(meta))
	}
	return b.String()
}

// window returns the [top, bottom) slice of entries to render given the cursor + viewport height.
// Each entry consumes two display rows for a session (title + metadata) plus a blank separator,
// so the window is sized conservatively against m.height; height 0 (no WindowSizeMsg) shows all.
func (m pickerModel) window() (int, int) {
	n := len(m.entries)
	if m.height <= 0 {
		return 0, n
	}
	// Budget ~3 rows per entry (title + metadata + separator), reserving rows for the two scroll
	// indicators plus the two WK-05 top/bottom padding blank lines (View always emits both,
	// unconditionally, so they must come out of the same budget as the indicators). Always show at
	// least one entry.
	per := 3
	visible := (m.height - 4) / per
	if visible < 1 {
		visible = 1
	}
	if visible >= n {
		return 0, n
	}
	// Keep the cursor inside the window.
	top := m.cursor - visible/2
	if top < 0 {
		top = 0
	}
	if top+visible > n {
		top = n - visible
	}
	return top, top + visible
}

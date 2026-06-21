package sessioncli

import (
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/lipgloss"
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
type pickerModel struct {
	entries []entry
	cursor  int
	chosen  *entry // set on Enter
	quit    bool   // set on Esc / ctrl+c (exit without attaching)
	height  int    // viewport rows (from tea.WindowSizeMsg); 0 => unbounded
	styles  styleSet
	now     time.Time // reference instant for the humanizer (injected; defaults to time.Now)
}

// newPickerModel builds the model with the first entry pre-selected and the production styles.
func newPickerModel(entries []entry) pickerModel {
	return pickerModel{
		entries: entries,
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
// renderer diffs and repaints in place — never appended).
func (m pickerModel) View() string {
	var b strings.Builder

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
	return b.String()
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
	// indicators. Always show at least one entry.
	per := 3
	visible := (m.height - 2) / per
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

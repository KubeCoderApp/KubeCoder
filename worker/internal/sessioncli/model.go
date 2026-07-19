package sessioncli

import (
	"strings"
	"time"

	"github.com/charmbracelet/lipgloss"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// chevron is the selected-row marker; unselected rows indent by the same visible width so titles
// line up. The chevron rune + trailing space is two display cells wide.
const (
	chevron      = "❯ "
	chevronBlank = "  "
)

// styleSet holds the Lipgloss styles the views render with, built once. Colors are adaptive
// (light/dark) per WK-05: accent for the selected title + chevron, muted for the metadata line.
// Unselected titles use the terminal default fg (no color set), only bold.
type styleSet struct {
	selectedTitle   lipgloss.Style // bold + accent (selected row title + chevron)
	unselectedTitle lipgloss.Style // bold, terminal default fg
	meta            lipgloss.Style // muted metadata line
	scroll          lipgloss.Style // muted scroll indicators
	tabIdle         lipgloss.Style // bold + light fg (an unselected tab, tabApp)
	tabSelected     lipgloss.Style // bold, dark fg on a purple background (the selected tab, tabApp)
}

func newStyleSet() styleSet {
	accent := lipgloss.AdaptiveColor{Light: "#5769f7", Dark: "#b1b9f9"}
	muted := lipgloss.AdaptiveColor{Light: "#666666", Dark: "#999999"}
	// The tab chrome: bold throughout, an idle tab in a light foreground and the selected one
	// inverted onto a purple background with a dark font. The purple/dark pair is FIXED rather than
	// adaptive because it is a filled cell — dark text on this purple reads the same against a light
	// and a dark terminal — while the idle foreground stays adaptive like the rest of the set, so
	// "light" does not mean "invisible" on a light background (WK-05).
	light := lipgloss.AdaptiveColor{Light: "#8a8a8a", Dark: "#d4d4d4"}
	tabPurple := lipgloss.Color("#7d56f4")
	tabDark := lipgloss.Color("#1a1a2e")
	return styleSet{
		selectedTitle:   lipgloss.NewStyle().Bold(true).Foreground(accent),
		unselectedTitle: lipgloss.NewStyle().Bold(true),
		meta:            lipgloss.NewStyle().Foreground(muted),
		scroll:          lipgloss.NewStyle().Foreground(muted),
		tabIdle:         lipgloss.NewStyle().Bold(true).Foreground(light),
		tabSelected:     lipgloss.NewStyle().Bold(true).Foreground(tabDark).Background(tabPurple),
	}
}

// sessionView is the session-list view of the program: the rows the operator picks a session from,
// plus the Ctrl+A cwd-scoped <-> all-folders toggle (WK-14). It is a VIEW, not a tea.Model —
// sessionApp (app.go) owns the keymap, the viewport height and the frame, so the two views cannot
// drift apart in geometry the way two independent models did.
//
// It holds the full session list + the calling pwd + the attached set, so the Ctrl+A rebuild needs
// NO new localhost call.
type sessionView struct {
	resp       contracts.SessionListResponse // the full list, for the Ctrl+A rebuild
	pwd        string                        // the cwd-scope filter
	attached   map[string]bool               // already-attached session names to hide (WK-01), re-applied on the Ctrl+A rebuild
	allFolders bool                          // false: cwd-scoped (default); true: all folders (Ctrl+A)
	entries    []entry
	cursor     int
	now        time.Time // reference instant for the humanizer (injected)
}

// newSessionView builds the view from the full list scoped to pwd, hiding the already-attached
// sessions (WK-01), with the first row pre-selected. Ctrl+A later toggles to the all-folders view
// and re-applies the same attached filter.
func newSessionView(resp contracts.SessionListResponse, pwd string, attached map[string]bool, now time.Time) sessionView {
	return sessionView{
		resp:     resp,
		pwd:      pwd,
		attached: attached,
		entries:  buildEntries(resp, pwd, attached),
		cursor:   0,
		now:      now,
	}
}

// toggleAllFolders flips the cwd-scoped (default) <-> all-folders view (WK-14) and rebuilds the rows
// from the HELD list — no new localhost call — clamping the cursor into the (possibly shorter) new
// list.
//
// The two builders are deliberately different VIEWS, not one list filtered twice: the cwd-scoped
// view lists sessions in ALL states (D082), while the all-folders view is RUNNING-only, because a
// cross-folder reconnect only makes sense for a live session — collapsing them would let a stopped
// session be picked here and routed into an open against dead tmux. Both re-apply the attached
// filter, so a session hidden in one view never reappears in the other.
func (v sessionView) toggleAllFolders() sessionView {
	v.allFolders = !v.allFolders
	if v.allFolders {
		v.entries = buildAllFolderEntries(v.resp, v.attached)
	} else {
		v.entries = buildEntries(v.resp, v.pwd, v.attached)
	}
	v.cursor = clampCursor(v.cursor, len(v.entries))
	return v
}

// footer is the session view's one-line Ctrl+A toggle hint: it advertises the key and the action it
// WOULD take from the current state — "all folders" while cwd-scoped, "this folder only" while
// expanded. It surfaces a toggle that is otherwise invisible (WK-14) and is the frame's closing
// line, with no blank line above it.
func (v sessionView) footer() string {
	if v.allFolders {
		return "ctrl+a · this folder only"
	}
	return "ctrl+a · all folders"
}

// renderEntry renders row i as its display LINES: a session is two (bold title + muted ` · `-joined
// metadata), a synthetic row one bold line. The selected row carries the accent chevron; an
// unselected row indents by the chevron width so titles align. The line count is what the frame's
// per-row budget is derived from (sessionRowsPer, app.go).
func (v sessionView) renderEntry(i int, styles styleSet) []string {
	e := v.entries[i]

	var title string
	if i == v.cursor {
		title = styles.selectedTitle.Render(chevron + e.title())
	} else {
		title = chevronBlank + styles.unselectedTitle.Render(e.title())
	}
	if e.isSynthetic {
		return []string{title}
	}
	// cwd is rendered relative-under-/work (WK-12); the stored cwd keeps the absolute form.
	meta := strings.Join([]string{humanize(e.lastActivityAt, v.now), displayCwd(e.cwd)}, " · ")
	return []string{title, chevronBlank + styles.meta.Render(meta)}
}

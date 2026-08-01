package sessioncli

import (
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
	tabIdle         lipgloss.Style // bold, terminal default fg (an unselected tab, tabApp)
	tabSelected     lipgloss.Style // bold, black fg on the accent background (the selected tab, tabApp)
}

func newStyleSet() styleSet {
	accent := lipgloss.AdaptiveColor{Light: "#5769f7", Dark: "#b1b9f9"}
	muted := lipgloss.AdaptiveColor{Light: "#666666", Dark: "#999999"}
	return styleSet{
		selectedTitle:   lipgloss.NewStyle().Bold(true).Foreground(accent),
		unselectedTitle: lipgloss.NewStyle().Bold(true),
		meta:            lipgloss.NewStyle().Foreground(muted),
		scroll:          lipgloss.NewStyle().Foreground(muted),
		// The selected tab fills with the SAME adaptive accent as the selected ROW's title, so the two
		// can never disagree about what "selected" looks like; black on either half of that pair reads.
		// An idle tab carries no colour of its own — bold against the terminal's own foreground, like
		// an unselected row title.
		tabIdle:     lipgloss.NewStyle().Bold(true),
		tabSelected: lipgloss.NewStyle().Bold(true).Foreground(lipgloss.Color("#000000")).Background(accent),
	}
}

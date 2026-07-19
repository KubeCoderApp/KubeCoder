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

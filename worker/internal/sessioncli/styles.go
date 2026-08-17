package sessioncli

import (
	"charm.land/lipgloss/v2"
)

// chevron marks the row a press would act on — the hovered row while the pointer is over one, the
// cursor row otherwise (tabApp.chevronRow) — and every other row indents by the same visible width so
// titles line up. The chevron rune + trailing space is two display cells wide.
const (
	chevron      = "❯ "
	chevronBlank = "  "
)

// defaultDarkBackground is the terminal background the picker assumes until Bubble Tea answers its
// background-colour query — and forever when no answer comes, which `kc session > file` makes a
// permanent case: the picker gates on STDIN being a terminal while the query needs the OUTPUT to be
// one. Dark is the safe half of the pair, and Lip Gloss's own detection assumes it too whenever it
// cannot tell.
const defaultDarkBackground = true

// styleSet holds the Lipgloss styles the picker renders with: accent for the selected title +
// chevron, muted for the metadata line (WK-05). Unselected titles use the terminal default fg (no
// color set), only bold.
//
// The light/dark pair is resolved HERE rather than per-render, because Lip Gloss has no adaptive
// colour type and no global renderer to detect a background through: the caller supplies the answer
// and the whole set is rebuilt when it changes (tabApp.Update).
type styleSet struct {
	selectedTitle   lipgloss.Style // bold + accent (the cursor row's title, and its chevron when it carries one)
	unselectedTitle lipgloss.Style // bold, terminal default fg (every other row's title, and its chevron on hover)
	meta            lipgloss.Style // muted metadata line
	scroll          lipgloss.Style // muted scroll indicators
	tabIdle         lipgloss.Style // bold, terminal default fg (an unselected tab, tabApp)
	tabSelected     lipgloss.Style // bold, black fg on the accent background (the selected tab, tabApp)
}

// newStyleSet builds the picker's styles for a terminal whose background is dark (darkBackground) or
// light. In each pair the light member renders on a LIGHT background and the dark member on a dark
// one.
func newStyleSet(darkBackground bool) styleSet {
	lightDark := lipgloss.LightDark(darkBackground)
	accent := lightDark(lipgloss.Color("#5769f7"), lipgloss.Color("#b1b9f9"))
	muted := lightDark(lipgloss.Color("#666666"), lipgloss.Color("#999999"))
	return styleSet{
		selectedTitle:   lipgloss.NewStyle().Bold(true).Foreground(accent),
		unselectedTitle: lipgloss.NewStyle().Bold(true),
		meta:            lipgloss.NewStyle().Foreground(muted),
		scroll:          lipgloss.NewStyle().Foreground(muted),
		// The selected tab fills with the SAME accent as the selected ROW's title, so the two can never
		// disagree about what "selected" looks like; black on either half of that pair reads. An idle tab
		// carries no colour of its own — bold against the terminal's own foreground, like an unselected
		// row title.
		tabIdle:     lipgloss.NewStyle().Bold(true),
		tabSelected: lipgloss.NewStyle().Bold(true).Foreground(lipgloss.Color("#000000")).Background(accent),
	}
}

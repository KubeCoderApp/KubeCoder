package sessioncli

import (
	"testing"

	"charm.land/lipgloss/v2"
)

// R3: the selected TAB and the selected ROW render in the same accent, on BOTH terminal backgrounds,
// so the two halves of "what is selected" can never disagree. The tab's own foreground is black,
// which reads on both halves of the accent pair.
func TestSelectedTabFollowsTheAccentPalette(t *testing.T) {
	for _, dark := range []bool{false, true} {
		s := newStyleSet(dark)

		if got, want := s.tabSelected.GetBackground(), s.selectedTitle.GetForeground(); got != want {
			t.Errorf("dark=%v: selected tab background = %v, want the selected row's accent %v", dark, got, want)
		}
		if got := s.tabSelected.GetForeground(); got != lipgloss.Color("#000000") {
			t.Errorf("dark=%v: selected tab foreground = %v, want #000000", dark, got)
		}
	}
}

// R3: the accent is LIGHT/DARK ADAPTIVE — a light terminal and a dark one render the accent and the
// muted colour differently. Lipgloss carries no adaptive colour type, so nothing but this assertion
// stands between the palette and a fixed colour that reads on only one of the two.
func TestPaletteDiffersByTerminalBackground(t *testing.T) {
	light, dark := newStyleSet(false), newStyleSet(true)

	if got, other := light.selectedTitle.GetForeground(), dark.selectedTitle.GetForeground(); got == other {
		t.Errorf("accent = %v on both backgrounds, want a light/dark pair (a fixed colour is what R3 retires)", got)
	}
	if got, other := light.meta.GetForeground(), dark.meta.GetForeground(); got == other {
		t.Errorf("muted colour = %v on both backgrounds, want a light/dark pair", got)
	}
}

// R3: an idle tab is bold ONLY — it carries no colour of its own, so it inherits the terminal's
// foreground exactly like an unselected row title.
func TestIdleTabIsBoldWithNoColour(t *testing.T) {
	s := newStyleSet(defaultDarkBackground)

	if !s.tabIdle.GetBold() || !s.tabSelected.GetBold() {
		t.Errorf("tab styles are bold=%v/%v, want both bold", s.tabIdle.GetBold(), s.tabSelected.GetBold())
	}
	if got := s.tabIdle.GetForeground(); got != s.unselectedTitle.GetForeground() {
		t.Errorf("idle tab foreground = %v, want the unselected title's (no colour set) %v", got, s.unselectedTitle.GetForeground())
	}
	if got := s.tabIdle.GetBackground(); got != s.unselectedTitle.GetBackground() {
		t.Errorf("idle tab background = %v, want none %v", got, s.unselectedTitle.GetBackground())
	}
}

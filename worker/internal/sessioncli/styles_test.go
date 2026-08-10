package sessioncli

import (
	"image/color"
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

// R3: the accent and the muted colour are LIGHT/DARK ADAPTIVE, and they are ORIENTED — the colour a
// LIGHT terminal gets is the darker half of its pair, because that is the half that reads on white.
// Lipgloss carries no adaptive colour type: v2 binds a pair to its background by ARGUMENT ORDER, so a
// transposition compiles and renders, and inequality alone would not see it.
func TestPaletteOrientsToTheTerminalBackground(t *testing.T) {
	light, dark := newStyleSet(false), newStyleSet(true)

	for _, pair := range []struct {
		name    string
		onLight color.Color
		onDark  color.Color
	}{
		{"accent", light.selectedTitle.GetForeground(), dark.selectedTitle.GetForeground()},
		{"muted", light.meta.GetForeground(), dark.meta.GetForeground()},
	} {
		if luminance(pair.onLight) >= luminance(pair.onDark) {
			t.Errorf("%s: the light terminal's %v is not darker than the dark terminal's %v — the pair is fixed or transposed",
				pair.name, pair.onLight, pair.onDark)
		}
	}
}

// luminance is perceived brightness (Rec. 709 coefficients), 0 for black and 1 for white — enough to
// tell which half of a light/dark pair is which.
func luminance(c color.Color) float64 {
	r, g, b, _ := c.RGBA()
	return (0.2126*float64(r) + 0.7152*float64(g) + 0.0722*float64(b)) / 0xffff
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

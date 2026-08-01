package sessioncli

import (
	"testing"

	"github.com/charmbracelet/lipgloss"
)

// R3: the selected TAB and the selected ROW render in the same adaptive accent, so the two halves of
// "what is selected" can never disagree — the property the fixed purple this replaced could not hold
// against a terminal whose palette rewrote it. The tab's own foreground is black, which reads on both
// halves of the accent pair.
func TestSelectedTabFollowsTheAccentPalette(t *testing.T) {
	s := newStyleSet()

	if got, want := s.tabSelected.GetBackground(), s.selectedTitle.GetForeground(); got != want {
		t.Errorf("selected tab background = %v, want the selected row's accent %v", got, want)
	}
	if got := s.tabSelected.GetForeground(); got != lipgloss.Color("#000000") {
		t.Errorf("selected tab foreground = %v, want #000000", got)
	}
	if _, adaptive := s.tabSelected.GetBackground().(lipgloss.AdaptiveColor); !adaptive {
		t.Errorf("selected tab background = %v, want the ADAPTIVE accent (a fixed colour is what R3 retires)", s.tabSelected.GetBackground())
	}
}

// R3: an idle tab is bold ONLY — it carries no colour of its own, so it inherits the terminal's
// foreground exactly like an unselected row title.
func TestIdleTabIsBoldWithNoColour(t *testing.T) {
	s := newStyleSet()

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

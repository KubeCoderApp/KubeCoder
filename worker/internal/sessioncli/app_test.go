package sessioncli

import (
	"fmt"
	"strings"
	"testing"

	tea "github.com/charmbracelet/bubbletea"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// --- CT-17 / finding (a): the frame carries no gratuitous padding ---

// CT-17: neither view puts a blank line above its footer, and neither pads the frame with a leading
// or trailing blank line. The footer is the frame's LAST line and a rendered row is its FIRST.
func TestFramesCarryNoPaddingAroundTheFooter(t *testing.T) {
	sessions := appWith(buildEntries(twoSessions(), testPwd, nil))
	folders := folderApp([]string{"KubeCoder", "Other"}, "/work/x")

	for _, tc := range []struct {
		name   string
		frame  string
		footer string
	}{
		{"session view", sessions.View(), "ctrl+a"},
		{"folder view", folders.View(), folderFooter},
	} {
		lines := strings.Split(tc.frame, "\n")
		last := lines[len(lines)-1]
		if !strings.Contains(last, tc.footer) {
			t.Errorf("%s: last line = %q, want the %q footer (no trailing pad below it)", tc.name, last, tc.footer)
		}
		if above := lines[len(lines)-2]; strings.TrimSpace(above) == "" {
			t.Errorf("%s: line above the footer = %q, want a rendered row — there must be no blank line above the footer", tc.name, above)
		}
		if strings.TrimSpace(lines[0]) == "" {
			t.Errorf("%s: first line = %q, want a rendered row (no leading pad)", tc.name, lines[0])
		}
		if strings.HasPrefix(tc.frame, "\n") || strings.HasSuffix(tc.frame, "\n") {
			t.Errorf("%s: frame %q must neither begin nor end with a blank line", tc.name, tc.frame)
		}
	}
}

// --- CT-19 / finding (c): the frame fits the viewport at every height ---

// manySessions seeds n same-cwd running sessions, so the session view has far more rows than any
// tested viewport can hold.
func manySessions(n int) contracts.SessionListResponse {
	var views []contracts.SessionView
	for i := 0; i < n; i++ {
		views = append(views, contracts.SessionView{
			Name:           fmt.Sprintf("sess%02d", i),
			State:          contracts.SessionStateRunning,
			Cwd:            testPwd,
			LastActivityAt: fixedNow,
		})
	}
	return contracts.SessionListResponse{Sessions: views}
}

// manyCands seeds n launch-folder candidates.
func manyCands(n int) []string {
	cands := make([]string, 0, n)
	for i := 0; i < n; i++ {
		cands = append(cands, fmt.Sprintf("cand%02d", i))
	}
	return cands
}

// CT-19: on ANY terminal height BOTH views render a frame that FITS the viewport — the line count
// never exceeds the height and the footer is always visible. The heights sweep well below the
// pre-rework minimums (the session frame could not go under 7 rows, the folder frame under 6), which
// is where the old `visible < 1 -> 1` clamp forced a row on screen and pushed the frame past the
// viewport. Inline that merely scrolled; inside an alternate screen there is no scrollback, so the
// overflow rows — the footer among them — are simply lost.
//
// The two views' budgets are deliberately NOT compared: a session row costs 3 display rows and a
// folder row 1, so their constants can never agree. What is asserted is the symptom.
func TestFramesFitEveryTerminalHeight(t *testing.T) {
	sessions := appWith(buildEntries(manySessions(30), testPwd, nil))
	folders := folderApp(manyCands(30), "/work/Other")

	for _, tc := range []struct {
		name   string
		app    sessionApp
		footer string
	}{
		{"session view", sessions, "ctrl+a"},
		{"folder view", folders, folderFooter},
	} {
		for height := 1; height <= 30; height++ {
			for _, cursor := range []int{0, 15, 29} {
				app := tc.app
				app.height = height
				if app.view == viewFolders {
					app.folders.cursor = cursor
				} else {
					app.sessions.cursor = cursor
				}

				frame := app.View()
				lines := strings.Split(frame, "\n")
				if len(lines) > height {
					t.Errorf("%s at height %d cursor %d: frame is %d lines, want <= %d (an alternate screen has no scrollback — the overflow is LOST, not scrolled)",
						tc.name, height, cursor, len(lines), height)
				}
				if !strings.Contains(frame, tc.footer) {
					t.Errorf("%s at height %d cursor %d: frame %q lost its %q footer, which must always be visible",
						tc.name, height, cursor, frame, tc.footer)
				}
			}
		}
	}
}

// CT-19: a viewport too small for even one row yields an EMPTY window rather than forcing a row on
// screen — that forcing clamp is the defect the alternate screen turns from cosmetic into
// content-eating. Height 0 (no tea.WindowSizeMsg yet — the program's very first frame) still shows
// every row.
func TestWindowBudgetEdges(t *testing.T) {
	// height 0 => no size known yet => every row.
	if top, bottom := window(10, 0, 0, sessionRowsPer, sessionRowGap); top != 0 || bottom != 10 {
		t.Errorf("window at height 0 = [%d,%d), want [0,10) (no size yet shows every row)", top, bottom)
	}
	// A viewport under the fixed rows shows NO rows rather than one that would overflow.
	for height := 1; height <= 4; height++ {
		top, bottom := window(10, 5, height, sessionRowsPer, sessionRowGap)
		if bottom-top != 0 {
			t.Errorf("session window at height %d = [%d,%d), want an EMPTY window (a session row costs %d display rows and cannot fit)", height, top, bottom, sessionRowsPer)
		}
	}
	// The budget is derived from the frame: a session row costs 3 rows less the 1-row separator
	// credit, over the 3 fixed rows — so 5 rows fit exactly one session, 8 rows exactly two.
	if _, bottom := window(10, 0, 5, sessionRowsPer, sessionRowGap); bottom != 1 {
		t.Errorf("session window at height 5 shows %d rows, want 1", bottom)
	}
	if _, bottom := window(10, 0, 8, sessionRowsPer, sessionRowGap); bottom != 2 {
		t.Errorf("session window at height 8 shows %d rows, want 2", bottom)
	}
	// A folder row costs 1 row over the same 3 fixed rows.
	if _, bottom := window(10, 0, 4, folderRowsPer, folderRowGap); bottom != 1 {
		t.Errorf("folder window at height 4 shows %d rows, want 1", bottom)
	}
	if _, bottom := window(10, 0, 9, folderRowsPer, folderRowGap); bottom != 6 {
		t.Errorf("folder window at height 9 shows %d rows, want 6", bottom)
	}
}

// --- CT-18 / finding (b): the folder view REPLACES the session view in place ---

// startNewApp builds the session-view program wired with a candidate fetch, the way newSessionApp
// does, so "Start new session" can route to the folder view.
func startNewApp(cands []string, err error) sessionApp {
	m := appWith(buildEntries(twoSessions(), testPwd, nil)) // [b, a, Start new]
	m.pwd = testPwd
	m.fetchCwds = func() ([]string, error) { return cands, err }
	return m
}

// CT-18: choosing "Start new session" REPLACES the frame with the launch-folder view — the same
// program swaps views, so the session rows are gone from the frame rather than sitting above an
// appended second one.
func TestStartNewReplacesTheSessionFrameInPlace(t *testing.T) {
	m := drive(startNewApp([]string{"KubeCoder/worker", "KubeCoder"}, nil), "down", "down", "enter")

	if m.view != viewFolders {
		t.Fatalf("view = %v, want the folder view after Start new session", m.view)
	}
	frame := m.View()
	if !strings.Contains(frame, "KubeCoder/worker") {
		t.Errorf("frame = %q, want the launch-folder candidates", frame)
	}
	if !strings.Contains(frame, folderFooter) {
		t.Errorf("frame = %q, want the folder view's cancel footer", frame)
	}
	// The session rows are REPLACED, not kept above the folder rows.
	for _, gone := range []string{"ctrl+a", startNewLabel} {
		if strings.Contains(frame, gone) {
			t.Errorf("frame = %q still carries %q from the session view; the folder view must REPLACE the frame, not append below it", frame, gone)
		}
	}
}

// The transition renders a real frame while the candidate fetch is in flight — the fetch is a
// localhost round-trip, not an instant — and Esc cancels the create from it.
func TestFolderViewLoadingFrameWhileFetchInFlight(t *testing.T) {
	m := startNewApp([]string{"KubeCoder"}, nil)
	// Update WITHOUT pumping the fetch command, so the loading frame is what is on screen.
	next, cmd := drive(m, "down", "down").Update(keyMsg("enter"))
	if cmd == nil {
		t.Fatal("Start new session must return a candidate-fetch command")
	}
	loading := next.(sessionApp)
	if !loading.folders.loading {
		t.Fatal("the folder view must be marked loading until the candidates land")
	}
	frame := loading.View()
	if !strings.Contains(frame, folderLoadingLabel) {
		t.Errorf("frame = %q, want the %q row while the fetch is in flight", frame, folderLoadingLabel)
	}
	if !strings.Contains(frame, folderFooter) {
		t.Errorf("frame = %q, want the cancel footer during the fetch (Esc cancels at any point)", frame)
	}

	// Esc during the fetch cancels the create.
	cancelled, _ := loading.Update(keyMsg("esc"))
	if got := cancelled.(sessionApp).outcome; got.kind != outcomeCancel {
		t.Errorf("outcome = %+v, want outcomeCancel from an Esc during the fetch", got)
	}
}

// CT-19 + the one-program consequence: the viewport height CROSSES the view transition.
// tea.WindowSizeMsg arrives once at program start, never on a transition, so a folder view carrying
// its own height would start at 0 — "no size yet", which shows EVERY row — and render 40 candidates
// into an alternate screen that cannot scroll them. With a short candidate list this passes
// vacuously, so the list is deliberately longer than the terminal.
func TestHeightCrossesTheViewTransition(t *testing.T) {
	const height = 24

	m := startNewApp(manyCands(40), nil)
	sized, _ := m.Update(tea.WindowSizeMsg{Width: 80, Height: height})
	final := drive(sized.(sessionApp), "down", "down", "enter")

	if final.view != viewFolders {
		t.Fatalf("view = %v, want the folder view", final.view)
	}
	if final.height != height {
		t.Errorf("height after the transition = %d, want %d (the program owns the height, so it crosses the transition)", final.height, height)
	}
	frame := final.View()
	lines := strings.Split(frame, "\n")
	if len(lines) > height {
		t.Errorf("folder frame reached by the transition is %d lines, want <= %d (40 candidates must be windowed, not dumped unbounded)", len(lines), height)
	}
	if !strings.Contains(frame, "↓") {
		t.Errorf("folder frame = %q, want a scroll indicator: 40 candidates cannot fit %d rows", frame, height)
	}
	if !strings.Contains(frame, folderFooter) {
		t.Errorf("folder frame = %q, want the cancel footer still visible", frame)
	}
}

// --- the in-program create funnel (sessionApp.startNew / onCwds) ---

// The in-program fetch error keeps the funnel's fallback — create in the pwd, never a hard fail —
// and carries the warning OUT in the outcome instead of writing it into the live frame (CT-23).
func TestStartNewFetchErrorCreatesInPwdWithADeferredWarning(t *testing.T) {
	m := drive(startNewApp(nil, fmt.Errorf("discovery hiccup")), "down", "down", "enter")

	if m.outcome.kind != outcomeCreate || m.outcome.cwd != testPwd {
		t.Fatalf("outcome = %+v, want a create in the pwd %q", m.outcome, testPwd)
	}
	if !strings.Contains(m.outcome.warning, "discovery hiccup") || !strings.Contains(m.outcome.warning, "warning") {
		t.Errorf("outcome.warning = %q, want a visible warning naming the fetch error, carried out for the caller to print", m.outcome.warning)
	}
}

// No candidates on the in-program path creates in the pwd directly — the folder view never shows a
// dead-end empty list.
func TestStartNewNoCandidatesCreatesInPwd(t *testing.T) {
	m := drive(startNewApp(nil, nil), "down", "down", "enter")
	if m.outcome.kind != outcomeCreate || m.outcome.cwd != testPwd {
		t.Fatalf("outcome = %+v, want a create in the pwd %q with no folder view", m.outcome, testPwd)
	}
	if m.outcome.warning != "" {
		t.Errorf("outcome.warning = %q, want none (an empty candidate list is normal, not a fault)", m.outcome.warning)
	}
}

// CT-21 (WK-05): --cwd forces the launch cwd for EVERY create in the invocation — including the
// session view's "Start new session" row, which then skips the folder view and never fetches.
func TestStartNewUnderLaunchCwdSkipsTheFolderView(t *testing.T) {
	m := startNewApp(nil, nil)
	fetches := 0
	m.fetchCwds = func() ([]string, error) {
		fetches++
		return []string{"KubeCoder"}, nil
	}
	m.launchCwd, m.launchCwdSet = "/work/picked", true

	final := drive(m, "down", "down", "enter")
	if final.outcome.kind != outcomeCreate || final.outcome.cwd != "/work/picked" {
		t.Fatalf("outcome = %+v, want a create in the forced --cwd /work/picked", final.outcome)
	}
	if final.view != viewSessions {
		t.Errorf("view = %v, want the program to quit from the session view without ever showing the folder view", final.view)
	}
	if fetches != 0 {
		t.Errorf("candidates fetched %d times under --cwd, want 0", fetches)
	}
}

// The two Esc outcomes are distinct by VIEW, not by how the view was reached: an Esc on the folder
// view reached VIA "Start new session" cancels the create rather than stepping back to the session
// list, and carries no cwd — so a cancel can never silently start a session.
func TestEscOnTheTransitionedFolderViewCancelsTheCreate(t *testing.T) {
	m := drive(startNewApp([]string{"KubeCoder"}, nil), "down", "down", "enter", "esc")

	if m.outcome.kind != outcomeCancel {
		t.Fatalf("outcome = %+v, want outcomeCancel (Esc on the folder view abandons the create)", m.outcome)
	}
	if m.outcome.cwd != "" {
		t.Errorf("outcome carries cwd %q; a cancel must carry nothing to start", m.outcome.cwd)
	}
}

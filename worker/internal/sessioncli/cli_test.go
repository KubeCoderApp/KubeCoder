package sessioncli

import (
	"bytes"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// fakeClient is a scripted localclient.Client: List/Start/OpenExisting return canned values or
// errors and record their calls. startDeliverable/openDeliverable drive the transport branching
// (subscriber present vs absent); startSuppress records the suppressEmit flag each Start received
// (the --attach path); openCalls/openErr drive the open-existing route.
type fakeClient struct {
	listResp   contracts.SessionListResponse
	listErr    error
	listCalls  int
	startResp  contracts.SessionOpResult
	startErr   error
	startCalls int
	startCwds  []string

	startDeliverable bool
	startSuppress    []bool
	// startWindowIds / openWindowIds record the originating VS Code window id each call carried, so a
	// test asserts ONE env read reaches BOTH emitting routes (index-aligned with startCwds/openCalls);
	// startLaunchIds / openLaunchIds do the same for the extension-launched panel id.
	startWindowIds []string
	startLaunchIds []string

	openDeliverable bool
	openErr         error
	openCalls       []string
	openWindowIds   []string
	openLaunchIds   []string

	// cwds/configuredCwd/cwdsErr script the launch-folder candidate fetch (mirroring
	// listResp/listErr); an empty configuredCwd adds no row, so a test that does not set it sees the
	// candidates alone. cwdsCalls counts the calls so a test can assert Cwds was NOT consulted on a
	// path that builds no New tab.
	cwds          []string
	configuredCwd string
	cwdsErr       error
	cwdsCalls     int
}

func (f *fakeClient) List() (contracts.SessionListResponse, error) {
	f.listCalls++
	return f.listResp, f.listErr
}

func (f *fakeClient) Cwds() (contracts.SessionCwdsResponse, error) {
	f.cwdsCalls++
	if f.cwdsErr != nil {
		return contracts.SessionCwdsResponse{}, f.cwdsErr
	}
	return contracts.SessionCwdsResponse{Cwds: f.cwds, ConfiguredCwd: f.configuredCwd}, nil
}

func (f *fakeClient) Start(cwd, windowId, launchId string, suppressEmit bool) (contracts.SessionOpResult, bool, error) {
	f.startCalls++
	f.startCwds = append(f.startCwds, cwd)
	f.startSuppress = append(f.startSuppress, suppressEmit)
	f.startWindowIds = append(f.startWindowIds, windowId)
	f.startLaunchIds = append(f.startLaunchIds, launchId)
	return f.startResp, f.startDeliverable, f.startErr
}

func (f *fakeClient) OpenExisting(name, windowId, launchId string) (bool, error) {
	f.openCalls = append(f.openCalls, name)
	f.openWindowIds = append(f.openWindowIds, windowId)
	f.openLaunchIds = append(f.openLaunchIds, launchId)
	return f.openDeliverable, f.openErr
}

// recordAttach returns an Attach seam that records the requested name (and never execs).
func recordAttach(attached *[]string, err error) func(string) error {
	return func(name string) error {
		*attached = append(*attached, name)
		return err
	}
}

// scriptedRunner drives the program headlessly through Update with the scripted key strings (no real
// terminal): it feeds each key as a key-press message, executes any command the model returns and
// feeds the resulting message back the way Bubble Tea's event loop would, and stops as soon as the
// model quits.
// This is the test analogue of tea.NewProgram(m).Run().
func scriptedRunner(keys ...string) func(tea.Model) (tea.Model, error) {
	return func(m tea.Model) (tea.Model, error) {
		cur := m
		for _, k := range keys {
			next, cmd := cur.Update(keyMsg(k))
			var quit bool
			cur, quit = pump(next, cmd)
			if quit {
				break
			}
		}
		return cur, nil
	}
}

// pump executes cmd — and any command the resulting message produces in turn — feeding each message
// back into the model the way Bubble Tea's event loop does, and reports whether the model quit.
func pump(m tea.Model, cmd tea.Cmd) (tea.Model, bool) {
	for cmd != nil {
		msg := cmd()
		if _, quit := msg.(tea.QuitMsg); quit {
			return m, true
		}
		m, cmd = m.Update(msg)
	}
	return m, false
}

// keyMsg builds the key-press message a terminal sends for a key string ("up"/"down"/"left"/"right"/
// "home"/"end"/"enter"/"esc"/"k"/"j"/"ctrl+c"/"ctrl+a"). Every one of them round-trips: the model
// matches on msg.String(), which reproduces the string handed in here.
func keyMsg(s string) tea.KeyPressMsg {
	switch s {
	case "up":
		return tea.KeyPressMsg{Code: tea.KeyUp}
	case "down":
		return tea.KeyPressMsg{Code: tea.KeyDown}
	case "home":
		return tea.KeyPressMsg{Code: tea.KeyHome}
	case "end":
		return tea.KeyPressMsg{Code: tea.KeyEnd}
	case "left":
		return tea.KeyPressMsg{Code: tea.KeyLeft}
	case "right":
		return tea.KeyPressMsg{Code: tea.KeyRight}
	case "enter":
		return tea.KeyPressMsg{Code: tea.KeyEnter}
	case "esc":
		return tea.KeyPressMsg{Code: tea.KeyEsc}
	case "ctrl+c":
		return tea.KeyPressMsg{Code: 'c', Mod: tea.ModCtrl}
	case "ctrl+a":
		return tea.KeyPressMsg{Code: 'a', Mod: tea.ModCtrl}
	default:
		return tea.KeyPressMsg{Code: []rune(s)[0], Text: s}
	}
}

// fixedNow is the reference instant the row-render tests humanize against.
var fixedNow = time.Date(2026, 6, 20, 12, 0, 0, 0, time.UTC)

// testPwd is the absolute pwd the same-dir twoSessions() fixture is recorded in.
const testPwd = "/work/proj"

// twoSessions seeds two RUNNING rows in the SAME absolute dir (/work/proj): "a" (older) and "b"
// (newer). Both survive a /work/proj cwd filter, so the routing predicate counts two.
func twoSessions() contracts.SessionListResponse {
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	return contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "a", State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: older, Title: "a"},
		{Name: "b", State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: newer, Title: "b"},
	}}
}

// twoDirSessions seeds two RUNNING rows in DISTINCT absolute dirs (/work/a and /work/b): the
// cross-folder pair the Reconnect tab lists in full while the routing predicate counts only one.
func twoDirSessions() contracts.SessionListResponse {
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	return contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "in-a", State: contracts.SessionStateRunning, Cwd: "/work/a", LastActivityAt: older, Title: "in-a"},
		{Name: "in-b", State: contracts.SessionStateRunning, Cwd: "/work/b", LastActivityAt: newer, Title: "in-b"},
	}}
}

// runningView is a RUNNING SessionView in cwd (the bare routing count keys on running-in-cwd). Its
// title is its name — the wire field is required and never empty, so every fixture carries one.
func runningView(name, cwd string, at time.Time) contracts.SessionView {
	return contracts.SessionView{Name: name, State: contracts.SessionStateRunning, Cwd: cwd, LastActivityAt: at, Title: name}
}

// stoppedView is a STOPPED SessionView in cwd (it must count as 0 for the bare routing, Q1).
func stoppedView(name, cwd string, at time.Time) contracts.SessionView {
	return contracts.SessionView{Name: name, State: contracts.SessionStateStopped, Cwd: cwd, LastActivityAt: at, Title: name}
}

// baseDeps builds Deps with the given client + a scripted picker runner, recording attaches and
// capturing stdout/stderr, scoped to testPwd. Both clients are the one fake — production points them
// at the same daemon under two deadlines, so a test that cares WHICH one a call took overrides
// EmitClient with a second fake.
func baseDeps(client *fakeClient, attached *[]string, tty bool, keys ...string) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:           testPwd,
		Client:        client,
		EmitClient:    client,
		RunPicker:     scriptedRunner(keys...),
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(attached, nil),
		IsTTY:         func() bool { return tty },
		AttachedNames: func() map[string]bool { return nil },
	}
	return d, &out, &errb
}

// noPicker is a RunPicker seam that fails the test if the picker is ever constructed — used by the
// arms that must create or error WITHOUT a picker (a bare scriptedRunner() with no keys would
// silently return an unchosen model and pass).
func noPicker(t *testing.T, why string) func(tea.Model) (tea.Model, error) {
	return func(tea.Model) (tea.Model, error) {
		t.Helper()
		t.Fatalf("RunPicker must NOT be called: %s", why)
		return nil, nil
	}
}

// countingAttached returns an AttachedNames seam reporting `names` as attached and counting its
// calls, so a test can assert the seam is queried exactly ONCE per invocation.
func countingAttached(calls *int, names ...string) func() map[string]bool {
	return func() map[string]bool {
		*calls++
		set := map[string]bool{}
		for _, n := range names {
			set[n] = true
		}
		return set
	}
}

// pickerRun records the tabApp each RunPicker call is handed before driving it with a scripted key
// sequence. Asserting on the RECORDED program is what gives the tab/cursor/row assertions teeth:
// "the picker ran" says nothing about which tab it opened on or what its two tabs held.
type pickerRun struct {
	programs []tabApp
}

func (p *pickerRun) runner(keys ...string) func(tea.Model) (tea.Model, error) {
	return func(m tea.Model) (tea.Model, error) {
		p.programs = append(p.programs, m.(tabApp))
		return scriptedRunner(keys...)(m)
	}
}

// only returns the single program the invocation ran, failing if it ran none or several.
func (p *pickerRun) only(t *testing.T) tabApp {
	t.Helper()
	if len(p.programs) != 1 {
		t.Fatalf("RunPicker ran %d programs, want exactly 1", len(p.programs))
	}
	return p.programs[0]
}

// rowNames returns the Reconnect rows' session names (for list-content assertions).
func rowNames(rows []sessionRow) []string {
	out := make([]string, 0, len(rows))
	for _, r := range rows {
		out = append(out, r.name)
	}
	return out
}

// folderDisplays returns the New rows' labels.
func folderDisplays(rows []folderEntry) []string {
	out := make([]string, 0, len(rows))
	for _, r := range rows {
		out = append(out, r.display)
	}
	return out
}

func contains(all []string, want string) bool {
	for _, s := range all {
		if s == want {
			return true
		}
	}
	return false
}

// --- the routing table (R1: bare / --new / --ui) ---

// Bare WITHOUT a TTY creates in the caller's cwd and consults NOTHING: neither the session list nor
// the candidate list is fetched, and no picker is constructed.
func TestBareNoTTYZeroRunningCreatesInCwd(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	d, _, _ := baseDeps(client, &attached, false)
	d.RunPicker = noPicker(t, "no TTY means create, never pick")

	if code := Connect(d, ConnectAuto); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != testPwd {
		t.Fatalf("start cwds = %v, want [%q]", client.startCwds, testPwd)
	}
	if client.listCalls != 0 || client.cwdsCalls != 0 {
		t.Errorf("listCalls=%d cwdsCalls=%d, want 0 and 0 (bare without a TTY consults nothing)", client.listCalls, client.cwdsCalls)
	}
	if len(attached) != 0 {
		t.Errorf("attached = %v, want none (there is no terminal to attach in)", attached)
	}
}

// PD-1 (ruled 2026-07-19, option (c)): without a TTY bare `kc session` NEVER reuses — it creates a
// fresh session in the caller's cwd whatever running unattached sessions sit there. This is a
// deliberate behaviour change from the pre-rework surface, where exactly one running in-cwd session
// was opened non-interactively. `kc session attach <name>` is the non-interactive way to reach a
// specific existing session. Do not "fix" this back.
func TestBareNoTTYWithRunningInCwdStillCreatesPD1(t *testing.T) {
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, fixedNow)}},
		startResp:       contracts.SessionOpResult{Name: "claude-2"},
		openDeliverable: true,
	}
	var attached []string
	d, _, _ := baseDeps(client, &attached, false)
	d.RunPicker = noPicker(t, "no TTY means create, never pick")

	if code := Connect(d, ConnectAuto); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if client.startCalls != 1 || client.startCwds[0] != testPwd {
		t.Errorf("start cwds = %v (%d calls), want exactly one start in %q (PD-1)", client.startCwds, client.startCalls, testPwd)
	}
	if len(client.openCalls) != 0 {
		t.Errorf("OpenExisting = %v, want none (PD-1: no TTY never reuses)", client.openCalls)
	}
	if len(attached) != 0 {
		t.Errorf("attached = %v, want none (there is no terminal to attach in)", attached)
	}
}

// The no-TTY create paths must NEVER exec an attach — the defect this closes (live verification of
// slice 097 against prd, finding 2). The load-bearing assertion is that Attach is not INVOKED: the
// production seam is a syscall.Exec that succeeds, so the failure comes from tmux after this process
// image is gone, and the recording fake's always-nil error means an exit-code assertion alone would
// pass against the broken code just as it does against the fixed one.
func TestNoTTYCreateNeverAttaches(t *testing.T) {
	// Auto transport (bare `kc session` and `--new`): the create SUCCEEDED, so it exits 0 saying so.
	// It reports honestly — no VS Code window was listening and there was no terminal — and names the
	// session plus the one command that reaches it.
	for _, mode := range []struct {
		name string
		mode ConnectMode
	}{{"bare", ConnectAuto}, {"--new", ConnectNew}} {
		t.Run("auto/"+mode.name, func(t *testing.T) {
			client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}}
			var attached []string
			d, out, errb := baseDeps(client, &attached, false)
			d.RunPicker = noPicker(t, "no TTY means create, never pick")

			if code := Connect(d, mode.mode); code != 0 {
				t.Fatalf("exit = %d, want 0 (the create succeeded)", code)
			}
			if len(attached) != 0 {
				t.Fatalf("attached = %v, want none: tmux attach cannot succeed without a terminal", attached)
			}
			if client.startCalls != 1 {
				t.Errorf("startCalls = %d, want 1 (the create still happens — PD-1)", client.startCalls)
			}
			printed := out.String()
			if !strings.Contains(printed, `Started session "claude-2"`) {
				t.Errorf("stdout = %q, want it to name the created session", printed)
			}
			if !strings.Contains(printed, "kc session attach claude-2") {
				t.Errorf("stdout = %q, want it to point at the command that reaches the session", printed)
			}
			if strings.Contains(printed, "Opening session") {
				t.Errorf("stdout = %q, must NOT claim a VS Code window was involved", printed)
			}
			if errb.Len() != 0 {
				t.Errorf("stderr = %q, want nothing (a successful create is not a failure)", errb.String())
			}
		})
	}

	// --attach names the attach explicitly, so without a terminal it REFUSES rather than degrading —
	// and refuses as a precondition, before any client call, so it never exits non-zero having created
	// a session anyway (which would reproduce the very defect this test guards).
	for _, mode := range []struct {
		name string
		mode ConnectMode
	}{{"bare", ConnectAuto}, {"--new", ConnectNew}} {
		t.Run("--attach/"+mode.name, func(t *testing.T) {
			client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}}
			var attached []string
			d, out, errb := baseDeps(client, &attached, false)
			d.Transport = TransportAttach
			d.RunPicker = noPicker(t, "--attach without a terminal refuses; it never picks")

			if code := Connect(d, mode.mode); code != 1 {
				t.Fatalf("exit = %d, want 1 (--attach was asked for by name and cannot be honoured)", code)
			}
			if client.startCalls != 0 || len(client.openCalls) != 0 {
				t.Errorf("startCalls=%d openCalls=%v, want none: the refusal must not leave a session behind", client.startCalls, client.openCalls)
			}
			if len(attached) != 0 {
				t.Errorf("attached = %v, want none", attached)
			}
			if !strings.Contains(errb.String(), "--attach needs a terminal") {
				t.Errorf("stderr = %q, want a clear message naming the missing terminal", errb.String())
			}
			if out.Len() != 0 {
				t.Errorf("stdout = %q, want nothing (the refusal goes to stderr)", out.String())
			}
		})
	}

	// `--ui --attach` without a terminal fails on --ui: both refusals are true, and the one reported
	// names the mode the invocation IS rather than the transport modifying it (CT-10's exact line,
	// which live verification matched, does not move).
	t.Run("--ui --attach reports the --ui refusal", func(t *testing.T) {
		client := &fakeClient{listResp: twoSessions(), cwds: []string{"KubeCoder"}}
		var attached []string
		d, _, errb := baseDeps(client, &attached, false)
		d.Transport = TransportAttach
		d.RunPicker = noPicker(t, "--ui without a TTY must error out, never construct the program")

		if code := Connect(d, ConnectUI); code != 1 {
			t.Fatalf("exit = %d, want 1", code)
		}
		if !strings.Contains(errb.String(), "--ui needs a terminal") {
			t.Errorf("stderr = %q, want the --ui refusal", errb.String())
		}
		if client.startCalls != 0 || len(attached) != 0 {
			t.Errorf("startCalls=%d attached=%v, want neither", client.startCalls, attached)
		}
	})
}

// Bare ON a TTY with 0 running-in-cwd creates in the caller's cwd, with NO picker and — the fetch
// this arm must not pay for — no candidate fetch either. A lone STOPPED in-cwd session still counts
// as 0 (Q1: never auto-open a dead session).
func TestBareTTYZeroRunningCreatesWithoutPickerOrFetch(t *testing.T) {
	client := &fakeClient{
		listResp:  contracts.SessionListResponse{Sessions: []contracts.SessionView{stoppedView("dead", testPwd, fixedNow)}},
		cwds:      []string{"KubeCoder"},
		startResp: contracts.SessionOpResult{Name: "claude-2"},
	}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true)
	d.RunPicker = noPicker(t, "0 running in cwd creates directly")

	if code := Connect(d, ConnectAuto); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != testPwd {
		t.Fatalf("start cwds = %v, want [%q]", client.startCwds, testPwd)
	}
	if client.cwdsCalls != 0 {
		t.Errorf("Cwds() consulted %d times, want 0 (the 0-branch builds no New tab, so it pays for no fetch)", client.cwdsCalls)
	}
}

// Q2/Q2a: bare on a TTY with >=1 running-in-cwd opens the picker on RECONNECT, with the cursor on the
// most-recently-active row belonging to the CALLING cwd. The list itself is the full cross-folder one
// — a newer session in another folder sits above the in-cwd row, so the cursor is deliberately NOT
// index 0 and the assertion has teeth. A reflexive Enter therefore opens the in-cwd session.
func TestBareTTYRunningInCwdOpensReconnectWithCwdAwareCursor(t *testing.T) {
	newest := time.Date(2026, 6, 19, 15, 0, 0, 0, time.UTC)
	mid := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	oldest := time.Date(2026, 6, 19, 9, 0, 0, 0, time.UTC)
	client := &fakeClient{
		listResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
			runningView("elsewhere-newest", "/work/other", newest),
			runningView("here-mid", testPwd, mid),
			runningView("here-oldest", testPwd, oldest),
		}},
		cwds:            []string{"KubeCoder"},
		openDeliverable: true,
	}
	var attached []string
	var runs pickerRun
	d, out, _ := baseDeps(client, &attached, true)
	d.RunPicker = runs.runner("enter")

	if code := Connect(d, ConnectAuto); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	m := runs.only(t)
	if m.tab != tabReconnect {
		t.Errorf("initial tab = %v, want tabReconnect (bare with >=1 in-cwd session opens on Reconnect)", m.tab)
	}
	if got := rowNames(m.sessions); len(got) != 3 || got[0] != "elsewhere-newest" {
		t.Fatalf("Reconnect rows = %v, want the full cross-folder list most-recently-active first", got)
	}
	if m.sessionCursor != 1 {
		t.Errorf("Reconnect cursor = %d, want 1 (here-mid: the most-recently-active row in the CALLING cwd, not the list's first row)", m.sessionCursor)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "here-mid" {
		t.Errorf("OpenExisting = %v, want [here-mid] (a reflexive Enter opens the in-cwd session)", client.openCalls)
	}
	if !strings.Contains(out.String(), `Opening session "here-mid" in VS Code`) {
		t.Errorf("stdout = %q, want the confirmation for here-mid", out.String())
	}
}

// --new always creates in the caller's cwd — no list, no picker, no folder view — even with running
// in-cwd sessions to reuse, and with no TTY requirement. It is identical to bare's no-TTY arm.
func TestNewAlwaysCreatesInCwd(t *testing.T) {
	for _, tty := range []bool{true, false} {
		t.Run(fmt.Sprintf("tty=%v", tty), func(t *testing.T) {
			client := &fakeClient{
				listResp:        twoSessions(),
				cwds:            []string{"KubeCoder"},
				startResp:       contracts.SessionOpResult{Name: "claude-3"},
				openDeliverable: true,
			}
			var attached []string
			d, _, _ := baseDeps(client, &attached, tty)
			d.RunPicker = noPicker(t, "--new never shows a picker")

			if code := Connect(d, ConnectNew); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if len(client.startCwds) != 1 || client.startCwds[0] != testPwd {
				t.Fatalf("start cwds = %v, want [%q]", client.startCwds, testPwd)
			}
			if len(client.openCalls) != 0 {
				t.Errorf("OpenExisting = %v, want none (--new never reuses)", client.openCalls)
			}
			if client.listCalls != 0 || client.cwdsCalls != 0 {
				t.Errorf("listCalls=%d cwdsCalls=%d, want 0 and 0 (--new consults nothing)", client.listCalls, client.cwdsCalls)
			}
		})
	}
}

// Locked decision 1: --ui ALWAYS opens on New, whatever the session counts, and reuses nothing
// automatically — including the count that would send bare `kc session` straight to a create (0) and
// the one that would send it to Reconnect (>=1).
func TestUIAlwaysOpensOnNew(t *testing.T) {
	for _, tc := range []struct {
		name string
		resp contracts.SessionListResponse
	}{
		{"no sessions at all", contracts.SessionListResponse{}},
		{"one running in cwd", contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, fixedNow)}}},
		{"two running in cwd", twoSessions()},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := &fakeClient{listResp: tc.resp, cwds: []string{"KubeCoder"}, openDeliverable: true}
			var attached []string
			var runs pickerRun
			d, _, _ := baseDeps(client, &attached, true)
			d.RunPicker = runs.runner("esc")

			if code := Connect(d, ConnectUI); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if m := runs.only(t); m.tab != tabNew {
				t.Errorf("initial tab = %v, want tabNew (--ui always opens on New)", m.tab)
			}
			if client.startCalls != 0 || len(client.openCalls) != 0 {
				t.Errorf("startCalls=%d openCalls=%v, want none (--ui never auto-reuses or auto-creates)", client.startCalls, client.openCalls)
			}
		})
	}
}

// --ui with the environment empty still opens: the Reconnect tab simply carries no rows, and the tab
// bar renders its count as 0 rather than looking broken.
func TestUIWithNoSessionsOpensWithAnEmptyReconnectTab(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}}
	var attached []string
	var runs pickerRun
	d, _, _ := baseDeps(client, &attached, true)
	d.RunPicker = runs.runner("esc")

	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	m := runs.only(t)
	if len(m.sessions) != 0 {
		t.Errorf("Reconnect rows = %v, want none", rowNames(m.sessions))
	}
	if !strings.Contains(plainBar(m), "Reconnect (0)") {
		t.Errorf("tab bar = %q, want it to advertise `Reconnect (0)`", plainBar(m))
	}
}

// plainBar renders the tab bar with its styling stripped.
func plainBar(m tabApp) string { return plain(m.tabBar()) }

// --ui without a TTY is a LOUD non-zero failure, not a silent fallback: the operator asked for the UI
// by name. The Bubble Tea program is never constructed, and the message points at what does work.
func TestUINoTTYErrorsAndNeverBuildsTheProgram(t *testing.T) {
	client := &fakeClient{listResp: twoSessions(), cwds: []string{"KubeCoder"}}
	var attached []string
	d, _, errb := baseDeps(client, &attached, false)
	d.RunPicker = noPicker(t, "--ui without a TTY must error out, never construct the program")

	if code := Connect(d, ConnectUI); code == 0 {
		t.Fatalf("exit = %d, want non-zero (--ui needs a terminal)", code)
	}
	if !strings.Contains(errb.String(), "terminal") {
		t.Errorf("stderr = %q, want a clear message naming the missing terminal", errb.String())
	}
	// R4: it must not send a caller who has no terminal at `kc session attach <name>`, which refuses
	// for exactly the same reason (Attach, attach.go). What it recommends has to work without one.
	if strings.Contains(errb.String(), "attach") {
		t.Errorf("stderr = %q, must not recommend a command that also needs a terminal", errb.String())
	}
	if client.startCalls != 0 || len(client.openCalls) != 0 {
		t.Errorf("startCalls=%d openCalls=%v, want none (--ui does not fall back to a create)", client.startCalls, client.openCalls)
	}
}

// The empty-pwd precondition is fatal on EVERY mode (D082) — an unknown pwd would mis-scope the
// routing count and start a session in the wrong place — and it fires before any list, fetch or
// picker.
func TestEmptyPwdIsFatalOnEveryMode(t *testing.T) {
	for _, mode := range []struct {
		name string
		mode ConnectMode
	}{{"bare", ConnectAuto}, {"--new", ConnectNew}, {"--ui", ConnectUI}} {
		t.Run(mode.name, func(t *testing.T) {
			client := &fakeClient{listResp: twoSessions(), cwds: []string{"KubeCoder"}}
			var attached []string
			d, _, errb := baseDeps(client, &attached, true)
			d.Pwd = ""
			d.RunPicker = noPicker(t, "an empty pwd is fatal before anything else")

			if code := Connect(d, mode.mode); code != 1 {
				t.Fatalf("exit = %d, want 1 (an empty pwd is fatal)", code)
			}
			if !strings.Contains(errb.String(), "cannot determine working directory") {
				t.Errorf("stderr = %q, want the empty-pwd message", errb.String())
			}
			if client.startCalls != 0 || client.listCalls != 0 {
				t.Errorf("startCalls=%d listCalls=%d, want 0 and 0", client.startCalls, client.listCalls)
			}
		})
	}
}

// A failed session list is a loud non-zero failure on both picker entries, with nothing started.
func TestListErrorFailsLoudly(t *testing.T) {
	for _, mode := range []struct {
		name string
		mode ConnectMode
	}{{"bare", ConnectAuto}, {"--ui", ConnectUI}} {
		t.Run(mode.name, func(t *testing.T) {
			client := &fakeClient{listErr: fmt.Errorf("worker down")}
			var attached []string
			d, _, errb := baseDeps(client, &attached, true)
			d.RunPicker = noPicker(t, "a failed list never reaches the picker")

			if code := Connect(d, mode.mode); code == 0 {
				t.Fatalf("exit = %d, want non-zero", code)
			}
			if !strings.Contains(errb.String(), "worker down") {
				t.Errorf("stderr = %q, want the client error", errb.String())
			}
			if client.startCalls != 0 || len(attached) != 0 {
				t.Errorf("startCalls=%d attached=%v, want none", client.startCalls, attached)
			}
		})
	}
}

// --- both picker entries build BOTH tabs ---

// The requirement that had no test before the rework: BOTH entries populate BOTH tabs. A tab built
// from nothing is resident in name only — an operator on the bare path would have no way to create
// from the picker (New is the only new-session path now), and one on --ui would find no sessions to
// reconnect to. Asserted on the ROWS, not on "a program was constructed".
func TestBothPickerEntriesPopulateBothTabs(t *testing.T) {
	for _, tc := range []struct {
		name string
		mode ConnectMode
		tab  tabKind
	}{
		{"bare on a TTY with a running in-cwd session", ConnectAuto, tabReconnect},
		{"--ui", ConnectUI, tabNew},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := &fakeClient{
				listResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
					runningView("here", testPwd, fixedNow),
					runningView("elsewhere", "/work/other", fixedNow.Add(-time.Hour)),
				}},
				cwds: []string{"KubeCoder/worker", "KubeCoder"},
			}
			var attached []string
			var runs pickerRun
			d, _, _ := baseDeps(client, &attached, true)
			d.RunPicker = runs.runner("esc")

			if code := Connect(d, tc.mode); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			m := runs.only(t)
			if m.tab != tc.tab {
				t.Errorf("initial tab = %v, want %v", m.tab, tc.tab)
			}
			if got := rowNames(m.sessions); len(got) != 2 || !contains(got, "here") || !contains(got, "elsewhere") {
				t.Errorf("Reconnect rows = %v, want both cross-folder sessions", got)
			}
			folders := folderDisplays(m.folders)
			if !contains(folders, "KubeCoder/worker") || !contains(folders, "KubeCoder") {
				t.Errorf("New rows = %v, want the launch-folder candidates", folders)
			}
		})
	}
}

// PD-2 is not --ui-only: a candidate-fetch FAILURE still opens a usable picker on BOTH entries — on
// the bare path the operator asked for a session, not for a folder list, so losing the picker to a
// folder-discovery hiccup would be the worst outcome available. The New tab still offers the target
// row, and the warning surfaces on stderr only AFTER the program has returned and the terminal is
// restored: a stderr write into a live alt-screen frame corrupts it.
func TestCandidateFetchErrorStillOpensAUsablePicker(t *testing.T) {
	for _, mode := range []struct {
		name string
		mode ConnectMode
	}{{"bare", ConnectAuto}, {"--ui", ConnectUI}} {
		t.Run(mode.name, func(t *testing.T) {
			client := &fakeClient{
				listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("here", testPwd, fixedNow)}},
				cwdsErr:         fmt.Errorf("discovery hiccup"),
				openDeliverable: true,
			}
			var attached []string
			var out, errb bytes.Buffer
			var runs pickerRun
			stderrDuringProgram := -1
			// The Reconnect tab is one arrow key away on --ui and already selected on bare, so the same
			// two-key script reaches the same row from either entry.
			keys := []string{"enter"}
			if mode.mode == ConnectUI {
				keys = []string{"right", "enter"}
			}
			d := Deps{
				Pwd:    testPwd,
				Client: client,
				RunPicker: func(m tea.Model) (tea.Model, error) {
					final, err := runs.runner(keys...)(m)
					stderrDuringProgram = errb.Len()
					return final, err
				},
				Out:           &out,
				Err:           &errb,
				Attach:        recordAttach(&attached, nil),
				IsTTY:         func() bool { return true },
				AttachedNames: func() map[string]bool { return nil },
			}

			if code := Connect(d, mode.mode); code != 0 {
				t.Fatalf("exit = %d, want 0 (a fetch error never costs the operator the picker)", code)
			}
			m := runs.only(t)
			if len(m.folders) != 1 || !m.folders[0].isTarget || m.folders[0].launchCwd != testPwd {
				t.Errorf("New rows = %+v, want exactly the target row launching %q", m.folders, testPwd)
			}
			if stderrDuringProgram != 0 {
				t.Errorf("stderr held %d bytes while the program was running, want 0 (the warning must ride out in the outcome)", stderrDuringProgram)
			}
			if !strings.Contains(errb.String(), "discovery hiccup") || !strings.Contains(errb.String(), "warning") {
				t.Errorf("stderr = %q, want the deferred fetch warning once the program returned", errb.String())
			}
			if len(client.openCalls) != 1 || client.openCalls[0] != "here" {
				t.Errorf("OpenExisting = %v, want [here] (the Reconnect tab still works)", client.openCalls)
			}
		})
	}
}

// An EMPTY candidate list is normal, not a fault: the picker still opens on both entries with a
// usable New tab (the target row) and NO warning, and Enter there creates in the target folder.
func TestEmptyCandidateListStillOpensAUsablePicker(t *testing.T) {
	for _, mode := range []struct {
		name string
		mode ConnectMode
		keys []string
	}{
		// bare opens on Reconnect, so it needs one left to reach New; --ui is already there.
		{"bare", ConnectAuto, []string{"left", "enter"}},
		{"--ui", ConnectUI, []string{"enter"}},
	} {
		t.Run(mode.name, func(t *testing.T) {
			client := &fakeClient{
				listResp:  contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("here", testPwd, fixedNow)}},
				cwds:      nil,
				startResp: contracts.SessionOpResult{Name: "claude-2"},
			}
			var attached []string
			var runs pickerRun
			d, _, errb := baseDeps(client, &attached, true)
			d.RunPicker = runs.runner(mode.keys...)

			if code := Connect(d, mode.mode); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			m := runs.only(t)
			if len(m.folders) != 1 || m.folders[0].launchCwd != testPwd {
				t.Errorf("New rows = %+v, want exactly the target row launching %q", m.folders, testPwd)
			}
			if len(client.startCwds) != 1 || client.startCwds[0] != testPwd {
				t.Errorf("start cwds = %v, want [%q] from the New tab's target row", client.startCwds, testPwd)
			}
			if errb.String() != "" {
				t.Errorf("stderr = %q, want none (an empty candidate list is normal, not a fault)", errb.String())
			}
		})
	}
}

// The invariant that bounds --cwd's caller-relative resolution: a launch cwd chosen on the NEW TAB is
// a /work-relative candidate string BY DESIGN (D087/D091) and must reach Start unresolved, so the
// worker re-roots it onto /work. Joining it onto the caller's pwd would send
// /work/KubeCoderTestRepo/KubeCoder. (Re-homed from task 01, where it necessarily targeted the
// create-path folder picker this rework deletes.)
func TestNewTabCandidateIsNotResolvedAgainstPwd(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	var runs pickerRun
	d, _, _ := baseDeps(client, &attached, true)
	d.Pwd = "/work/KubeCoderTestRepo"
	d.RunPicker = runs.runner("enter") // --ui opens on New, cursor 0 = the KubeCoder candidate

	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "KubeCoder" {
		t.Fatalf("start cwds = %v, want [KubeCoder] (a New-tab candidate stays /work-relative; only --cwd is resolved)", client.startCwds)
	}
}

// --- CT-09: --cwd under --ui aims the New tab, and never skips the picker ---

// uiCwdDeps builds Deps for a `--ui --cwd` run: a TTY, the recording picker runner, and the flag set.
func uiCwdDeps(client *fakeClient, runs *pickerRun, pwd, cwd string, keys ...string) Deps {
	var attached []string
	return Deps{
		Pwd:           pwd,
		Client:        client,
		RunPicker:     runs.runner(keys...),
		Out:           &bytes.Buffer{},
		Err:           &bytes.Buffer{},
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return true },
		AttachedNames: func() map[string]bool { return nil },
		LaunchCwd:     cwd,
		LaunchCwdSet:  true,
	}
}

// CT-09: --cwd naming a folder that IS a candidate pre-highlights that candidate — the unchanged
// behaviour when the target happens to be the pwd — and Enter launches the candidate string.
func TestUICwdMatchingACandidatePreHighlightsIt(t *testing.T) {
	client := &fakeClient{
		cwds:      []string{"KubeCoder/worker", "KubeCoder", "DesignAssistant"},
		startResp: contracts.SessionOpResult{Name: "claude-2"},
	}
	var runs pickerRun
	d := uiCwdDeps(client, &runs, "/work/Elsewhere", "/work/KubeCoder", "enter")

	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	m := runs.only(t)
	if m.folderCursor != 1 {
		t.Errorf("New cursor = %d, want 1 (the matching KubeCoder candidate)", m.folderCursor)
	}
	if len(m.folders) != 3 {
		t.Errorf("New rows = %v, want no target row when --cwd matches a candidate", folderDisplays(m.folders))
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "KubeCoder" {
		t.Errorf("start cwds = %v, want [KubeCoder]", client.startCwds)
	}
}

// CT-09: --cwd naming a folder OUTSIDE /work can match no candidate (workpath.Display returns it
// verbatim), so it becomes the target row — labelled `Requested folder (…)`, NOT `Current folder
// (…)`, because the operator is standing somewhere else — pre-selected, and launching the path
// verbatim. Without this the flag would be silently inert under --ui.
func TestUICwdOutsideWorkYieldsAPreSelectedRequestedFolderRow(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var runs pickerRun
	d := uiCwdDeps(client, &runs, "/work/Elsewhere", "/home/me/scratch", "enter")

	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	m := runs.only(t)
	if len(m.folders) != 2 || m.folderCursor != 1 {
		t.Fatalf("New rows = %v at cursor %d, want the target row appended AND pre-selected", folderDisplays(m.folders), m.folderCursor)
	}
	row := m.folders[1]
	if !row.isTarget {
		t.Errorf("row %+v is not marked as the target row", row)
	}
	if row.display != "Requested folder (/home/me/scratch)" {
		t.Errorf("target row label = %q, want %q — a --cwd row must not claim to be the current folder", row.display, "Requested folder (/home/me/scratch)")
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "/home/me/scratch" {
		t.Errorf("start cwds = %v, want [/home/me/scratch] (launched verbatim)", client.startCwds)
	}
}

// With NO --cwd an unmatched pwd still yields the UNSELECTED `Current folder (…)` row at cursor 0 —
// today's behaviour, unchanged.
func TestUIWithoutCwdKeepsTheUnselectedCurrentFolderRow(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}}
	var attached []string
	var runs pickerRun
	d, _, _ := baseDeps(client, &attached, true)
	d.Pwd = "/work/Other"
	d.RunPicker = runs.runner("esc")

	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	m := runs.only(t)
	if m.folderCursor != 0 {
		t.Errorf("New cursor = %d, want 0 (the first candidate, never the current-folder row)", m.folderCursor)
	}
	if len(m.folders) != 2 || m.folders[1].display != "Current folder (Other)" {
		t.Errorf("New rows = %v, want the unselected `Current folder (Other)` row appended", folderDisplays(m.folders))
	}
}

// `--cwd ""` is SET but names no folder — it is the worker-side "use the env.cwd default" form
// (CT-27), which the New tab can neither render nor match. Under --ui it therefore behaves as if no
// --cwd were given: the target falls back to the pwd and its row is the unselected current-folder one.
func TestUICwdEmptyBehavesAsNoCwd(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}}
	var runs pickerRun
	d := uiCwdDeps(client, &runs, "/work/Other", "", "esc")

	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	m := runs.only(t)
	if m.folderCursor != 0 {
		t.Errorf("New cursor = %d, want 0 (--cwd \"\" names no folder to pre-select)", m.folderCursor)
	}
	if len(m.folders) != 2 || m.folders[1].display != "Current folder (Other)" {
		t.Errorf("New rows = %v, want the unselected current-folder row", folderDisplays(m.folders))
	}
}

// CT-09's discriminating input, and the reason the pre-selection keys on what the target RESOLVES TO
// rather than on whether `--cwd` was passed: every one of these forms names the folder the operator
// is ALREADY standing in, so each must behave exactly as no flag at all — the unselected
// `Current folder (…)` row at cursor 0, never a pre-selected row labelled `Requested folder` for the
// current folder. A provenance rule passes the `--cwd ""` case above and fails every row here.
//
// The pwd is deliberately outside /work and not among the candidates, so the target row is reached
// (no candidate can match an absolute non-/work path) and the assertion is not vacuous.
func TestUICwdResolvingToThePwdBehavesAsNoCwd(t *testing.T) {
	const pwd = "/home/me/elsewhere"
	for _, tc := range []struct {
		name string
		flag string
	}{
		{"--cwd . (the card's form)", "."},
		{"--cwd ./ ", "./"},
		{"--cwd <the absolute pwd>", pwd},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := &fakeClient{cwds: []string{"KubeCoder", "Other"}}
			var runs pickerRun
			d := uiCwdDeps(client, &runs, pwd, tc.flag, "esc")

			if code := Connect(d, ConnectUI); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			m := runs.only(t)
			if m.folderCursor != 0 {
				t.Errorf("New cursor = %d, want 0: --cwd %q resolves to the pwd, so it must not move the highlight off the first candidate", m.folderCursor, tc.flag)
			}
			if len(m.folders) != 3 {
				t.Fatalf("New rows = %v, want the 2 candidates plus the target row", folderDisplays(m.folders))
			}
			if got := m.folders[2].display; got != "Current folder (/home/me/elsewhere)" {
				t.Errorf("target row label = %q, want the CURRENT-folder wording — --cwd %q names the folder the operator is standing in", got, tc.flag)
			}
		})
	}
}

// --ui must NOT skip the picker when --cwd is given: the flag aims the New tab, it does not replace it.
func TestUICwdNeverSkipsThePicker(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var runs pickerRun
	d := uiCwdDeps(client, &runs, "/work/Other", "/work/picked", "esc")

	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	runs.only(t) // the picker RAN
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0 (Esc cancelled; --cwd must not turn --ui into a create)", client.startCalls)
	}
}

// --- R2: --omit-current-folder reaches the New tab through every picker path ---

// The flag threads from Deps into the tab the picker actually runs: the current-folder row is gone
// and only the candidates remain, on BOTH picker entries — `--ui` and the bare-on-a-TTY path, which
// opens on Reconnect but keeps a New tab resident that must honour the flag just the same.
func TestOmitCurrentFolderDropsTheRowOnEveryPickerPath(t *testing.T) {
	for _, tc := range []struct {
		name string
		mode ConnectMode
		resp contracts.SessionListResponse
		tab  tabKind
	}{
		{"--ui", ConnectUI, contracts.SessionListResponse{}, tabNew},
		{"bare with a session in the cwd", ConnectAuto, twoSessions(), tabReconnect},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := &fakeClient{listResp: tc.resp, cwds: []string{"KubeCoder", "Other"}}
			var attached []string
			var runs pickerRun
			d, _, _ := baseDeps(client, &attached, true)
			d.RunPicker = runs.runner("esc")
			d.OmitCurrentFolder = true

			if code := Connect(d, tc.mode); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			m := runs.only(t)
			if m.tab != tc.tab {
				t.Fatalf("picker opened on tab %v, want %v", m.tab, tc.tab)
			}
			if got := folderDisplays(m.folders); len(got) != 2 || !contains(got, "KubeCoder") || !contains(got, "Other") {
				t.Errorf("New rows = %v, want exactly the two candidates with no current-folder row", got)
			}
			if m.folderCursor != 0 {
				t.Errorf("New cursor = %d, want 0", m.folderCursor)
			}
		})
	}
}

// The flag composes with --cwd rather than excluding it, and the composition follows the ROW, not the
// flag's provenance: `--cwd .` names the folder the operator is standing in, so its row is the
// current-folder one and the flag drops it; a --cwd naming somewhere else keeps its pre-selected
// `Requested folder (…)` row, which the flag never names.
func TestOmitCurrentFolderComposesWithCwd(t *testing.T) {
	const pwd = "/work/Other"
	for _, tc := range []struct {
		name       string
		cwd        string
		wantRows   []string
		wantCursor int
	}{
		{"--cwd . resolves to the pwd, so its row is dropped", ".", []string{"KubeCoder"}, 0},
		{"--cwd elsewhere keeps its requested-folder row", "/work/Scratch", []string{"KubeCoder", "Requested folder (Scratch)"}, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := &fakeClient{cwds: []string{"KubeCoder"}}
			var runs pickerRun
			d := uiCwdDeps(client, &runs, pwd, tc.cwd, "esc")
			d.OmitCurrentFolder = true

			if code := Connect(d, ConnectUI); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			m := runs.only(t)
			if got := folderDisplays(m.folders); len(got) != len(tc.wantRows) || got[len(got)-1] != tc.wantRows[len(tc.wantRows)-1] {
				t.Errorf("New rows = %v, want %v", got, tc.wantRows)
			}
			if m.folderCursor != tc.wantCursor {
				t.Errorf("New cursor = %d, want %d", m.folderCursor, tc.wantCursor)
			}
		})
	}
}

// The flag is honoured unconditionally: an env with no candidates leaves the New tab with NO rows
// rather than the current-folder row surviving as a last-one special case. The picker still runs (it
// is not a usage error), and Enter on that tab starts nothing.
func TestOmitCurrentFolderWithNoCandidatesLeavesAnEmptyTab(t *testing.T) {
	client := &fakeClient{}
	var attached []string
	var runs pickerRun
	d, _, _ := baseDeps(client, &attached, true)
	d.RunPicker = runs.runner("enter", "esc")
	d.OmitCurrentFolder = true

	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if m := runs.only(t); len(m.folders) != 0 {
		t.Errorf("New rows = %v, want none", folderDisplays(m.folders))
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0 (Enter on an empty tab decides nothing)", client.startCalls)
	}
}

// --- the configured launch folder is always on the New tab ---

// The folder a cwd-less start launches in is offered whatever discovery found: it heads the list when
// discovery missed it (no tracked CLAUDE.md), it is never listed twice — not when discovery already
// has it, and not when it is also the folder the operator is standing in — and
// `--omit-current-folder`, the VS Code extension's form, keeps it. Enter launches its own
// /work-relative string, like any candidate.
func TestConfiguredLaunchFolderIsAlwaysOffered(t *testing.T) {
	for _, tc := range []struct {
		name        string
		cwds        []string
		configured  string
		omit        bool
		wantRows    []string
		wantCursor  int
		wantStarted string
	}{
		{"missing from discovery, it heads the list", []string{"Other"}, "KubeCoder", false,
			[]string{"KubeCoder", "Other", "Current folder (proj)"}, 0, "KubeCoder"},
		{"already a candidate, it is listed once where discovery put it", []string{"Other", "KubeCoder"}, "KubeCoder", false,
			[]string{"Other", "KubeCoder", "Current folder (proj)"}, 0, "Other"},
		{"also the current folder, it is listed once and pre-highlighted", []string{"Other"}, "proj", false,
			[]string{"proj", "Other"}, 0, "proj"},
		{"under --omit-current-folder, it stays", nil, "KubeCoder", true,
			[]string{"KubeCoder"}, 0, "KubeCoder"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := &fakeClient{cwds: tc.cwds, configuredCwd: tc.configured, startResp: contracts.SessionOpResult{Name: "claude-2"}}
			var attached []string
			var runs pickerRun
			d, _, _ := baseDeps(client, &attached, true)
			d.RunPicker = runs.runner("enter")
			d.OmitCurrentFolder = tc.omit

			if code := Connect(d, ConnectUI); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			m := runs.only(t)
			if got := folderDisplays(m.folders); !slices.Equal(got, tc.wantRows) {
				t.Errorf("New rows = %v, want %v", got, tc.wantRows)
			}
			if m.folderCursor != tc.wantCursor {
				t.Errorf("New cursor = %d, want %d", m.folderCursor, tc.wantCursor)
			}
			if len(client.startCwds) != 1 || client.startCwds[0] != tc.wantStarted {
				t.Errorf("start cwds = %v, want [%s]", client.startCwds, tc.wantStarted)
			}
		})
	}
}

// --- the create paths' --cwd (#244): a RELATIVE value resolves against the CALLER's shell cwd ---
//
// The flag is caller-cwd-relative, but the worker's single normaliser joins a relative cwd onto /work
// (config.ResolveLaunchCwd, D091) — correct for the New tab's /work-relative candidates and wrong for
// this flag. The CLI therefore makes a relative --cwd absolute against Deps.Pwd before it is sent.

// The full flag-form table, asserted on the cwd reaching Client.Start through BARE `kc session`'s
// create arm. The caller's pwd is /work/KubeCoderTestRepo — the card's own reproduction — so every
// relative row lands under it and NOT under /work.
func TestCwdFlagResolution(t *testing.T) {
	const pwd = "/work/KubeCoderTestRepo"
	for _, tc := range []struct {
		name string
		flag string
		want string
		why  string
	}{
		{"absolute stays verbatim", "/home/me/elsewhere", "/home/me/elsewhere", "an absolute --cwd is already unambiguous"},
		{"dot is the caller's pwd", ".", pwd, "`kc session --cwd .` must launch HERE, not in /work"},
		{"bare relative lands under the caller's pwd", "sub", pwd + "/sub", "the card's repro: /work/KubeCoderTestRepo/sub, not /work/sub"},
		{"dotted relative lands under the caller's pwd", "./sub/deep", pwd + "/sub/deep", "a leading ./ resolves the same way"},
		{"parent relative resolves upward from the caller's pwd", "..", "/work", "`..` is the caller's parent, not /work/.."},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
			var attached []string
			d, _, _ := baseDeps(client, &attached, true)
			d.Pwd = pwd
			d.LaunchCwd, d.LaunchCwdSet = tc.flag, true
			d.RunPicker = noPicker(t, "0 running in cwd creates directly")

			if code := Connect(d, ConnectAuto); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if len(client.startCwds) != 1 || client.startCwds[0] != tc.want {
				t.Fatalf("--cwd %q: start cwds = %v, want [%q] (%s)", tc.flag, client.startCwds, tc.want, tc.why)
			}
		})
	}
}

// The regression the resolution is most likely to introduce: a naive "make every --cwd absolute"
// would rewrite the EMPTY string to the caller's pwd and silently break the documented `--cwd ""`
// contract (presence via Flags().Changed("cwd"), value "" -> the worker applies the env.cwd default).
// It must stay empty on every create path.
func TestCwdFlagEmptyStaysEmptySoTheWorkerAppliesEnvCwd(t *testing.T) {
	for _, mode := range []struct {
		name string
		mode ConnectMode
	}{{"bare", ConnectAuto}, {"--new", ConnectNew}} {
		t.Run(mode.name, func(t *testing.T) {
			client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}}
			var attached []string
			d, _, _ := baseDeps(client, &attached, true)
			d.Pwd = "/work/KubeCoderTestRepo"
			d.LaunchCwd, d.LaunchCwdSet = "", true
			d.RunPicker = noPicker(t, "a create needs no picker")

			if code := Connect(d, mode.mode); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if len(client.startCwds) != 1 || client.startCwds[0] != "" {
				t.Fatalf("start cwds = %v, want [\"\"] (--cwd \"\" keeps meaning `use the env.cwd default`)", client.startCwds)
			}
		})
	}
}

// --cwd is a CREATE override: on the reuse path no create happens, so it is inert. The picker still
// runs and the chosen session opens, and Start is never reached.
func TestCwdFlagIsInertOnTheReusePath(t *testing.T) {
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, fixedNow)}},
		cwds:            []string{"KubeCoder"},
		openDeliverable: true,
	}
	var attached []string
	var runs pickerRun
	d, _, _ := baseDeps(client, &attached, true)
	d.LaunchCwd, d.LaunchCwdSet = "/some/forced/path", true
	d.RunPicker = runs.runner("enter")

	if code := Connect(d, ConnectAuto); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "claude" {
		t.Errorf("OpenExisting = %v, want [claude]", client.openCalls)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0 (no create -> --cwd is inert)", client.startCalls)
	}
}

// --- the attached-set: hidden once, hidden everywhere, queried once ---

// #139: a lone RUNNING in-cwd session that already has a tmux client attached is excluded from the
// routing count -> 0 -> create fresh; it is never mirrored into a second client.
func TestBareLoneAttachedSessionCreatesFresh(t *testing.T) {
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, fixedNow)}},
		startResp:       contracts.SessionOpResult{Name: "claude-2"},
		openDeliverable: true,
	}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true)
	d.AttachedNames = func() map[string]bool { return map[string]bool{"claude": true} }
	d.RunPicker = noPicker(t, "the lone in-cwd session is attached -> 0 unattached -> create fresh")

	if code := Connect(d, ConnectAuto); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if client.startCalls != 1 {
		t.Errorf("Start called %d times, want 1", client.startCalls)
	}
	if len(client.openCalls) != 0 {
		t.Errorf("OpenExisting = %v, want none (#139)", client.openCalls)
	}
}

// The attached-set filter is ADDITIVE to the state and headless filters, never a replacement: a
// STOPPED in-cwd session still counts as 0 whether or not it is attached (Q1 — never auto-open a dead
// session), and a headless one never counts at all.
func TestBareRoutingFiltersAreAdditive(t *testing.T) {
	client := &fakeClient{
		listResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
			stoppedView("dead", testPwd, fixedNow),
			{Name: "driven", Mode: contracts.SessionModeHeadless, State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: fixedNow},
		}},
		startResp: contracts.SessionOpResult{Name: "claude-2"},
	}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true)
	d.AttachedNames = func() map[string]bool { return map[string]bool{"dead": true} }
	d.RunPicker = noPicker(t, "a stopped + a headless row never count -> 0 -> create fresh")

	if code := Connect(d, ConnectAuto); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if client.startCalls != 1 || len(client.openCalls) != 0 {
		t.Errorf("startCalls=%d openCalls=%v, want 1 start / 0 open", client.startCalls, client.openCalls)
	}
}

// The attached-set is queried EXACTLY ONCE per invocation on every arm that reads it — including the
// picker arm, which takes the caller's set rather than re-querying tmux itself.
func TestAttachedNamesQueriedOncePerInvocation(t *testing.T) {
	cases := []struct {
		arm  string
		mode ConnectMode
		resp contracts.SessionListResponse
		keys []string
	}{
		{"bare, 0 running -> create", ConnectAuto, contracts.SessionListResponse{Sessions: []contracts.SessionView{stoppedView("dead", testPwd, fixedNow)}}, nil},
		{"bare, >=1 running -> picker", ConnectAuto, twoSessions(), []string{"esc"}},
		{"--ui -> picker", ConnectUI, twoSessions(), []string{"esc"}},
	}
	for _, tc := range cases {
		t.Run(tc.arm, func(t *testing.T) {
			client := &fakeClient{listResp: tc.resp, cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
			var attached []string
			var calls int
			d, _, _ := baseDeps(client, &attached, true, tc.keys...)
			d.AttachedNames = countingAttached(&calls)

			if code := Connect(d, tc.mode); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if calls != 1 {
				t.Errorf("AttachedNames called %d times, want exactly 1 (one tmux query per invocation)", calls)
			}
		})
	}
}

// --- buildSessionRows: the Reconnect tab's row set (locked decision 2) ---

// The tab is the FULL cross-folder list of running, unattached, non-headless sessions, sorted
// most-recently-active first — and it appends NO synthetic row, so an empty result is genuinely empty
// (locked decision 5).
func TestBuildSessionRowsCrossFolderRunningUnattached(t *testing.T) {
	at := fixedNow
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "old-in-a", State: contracts.SessionStateRunning, Cwd: "/work/a", LastActivityAt: at.Add(-2 * time.Hour), Title: "old-in-a"},
		{Name: "new-in-b", State: contracts.SessionStateRunning, Cwd: "/work/b", LastActivityAt: at, Title: "fix the bug"},
		{Name: "stopped", State: contracts.SessionStateStopped, Cwd: "/work/a", LastActivityAt: at, Title: "stopped"},
		{Name: "attached", State: contracts.SessionStateRunning, Cwd: "/work/a", LastActivityAt: at, Title: "attached"},
		{Name: "driven", Mode: contracts.SessionModeHeadless, State: contracts.SessionStateRunning, Cwd: "/work/a", LastActivityAt: at, Title: "driven"},
	}}

	rows := buildSessionRows(resp, map[string]bool{"attached": true})
	if got := rowNames(rows); len(got) != 2 || got[0] != "new-in-b" || got[1] != "old-in-a" {
		t.Fatalf("rows = %v, want [new-in-b old-in-a] (cross-folder, running + unattached + interactive, newest first)", got)
	}
	// The row title is the wire title VERBATIM — transcript-derived on one row, the daemon's name
	// fallback on the other. buildSessionRows adds no fallback of its own (the field is required and
	// never empty; a second `title or name` here would be dead code).
	if rows[0].title != "fix the bug" {
		t.Errorf("row title = %q, want the wire title %q", rows[0].title, "fix the bug")
	}
	if rows[1].title != "old-in-a" {
		t.Errorf("row title = %q, want the daemon-derived name fallback rendered verbatim", rows[1].title)
	}
	if rows[0].cwd != "/work/b" {
		t.Errorf("row cwd = %q, want the session's OWN absolute cwd (a cross-folder pick opens there)", rows[0].cwd)
	}
}

// An environment with nothing to reconnect to yields an EMPTY row set — no `Exit` / `Start new
// session` fallback pair, because those rows are gone.
func TestBuildSessionRowsEmptyIsEmpty(t *testing.T) {
	if rows := buildSessionRows(contracts.SessionListResponse{}, nil); len(rows) != 0 {
		t.Errorf("rows = %v, want none (the synthetic rows are gone)", rowNames(rows))
	}
}

// cwdRowCursor picks the FIRST row in the calling cwd (the rows are newest-first, so that is the
// most-recently-active one) and degrades to the first row when nothing matches, rather than to an
// out-of-range index.
func TestCwdRowCursor(t *testing.T) {
	rows := []sessionRow{
		{name: "elsewhere", cwd: "/work/other"},
		{name: "here-new", cwd: testPwd},
		{name: "here-old", cwd: testPwd},
	}
	if got := cwdRowCursor(rows, testPwd); got != 1 {
		t.Errorf("cursor = %d, want 1 (the most-recently-active in-cwd row)", got)
	}
	if got := cwdRowCursor(rows, "/work/nowhere"); got != 0 {
		t.Errorf("cursor = %d, want 0 (degrade to the first row, never out of range)", got)
	}
	if got := cwdRowCursor(nil, testPwd); got != 0 {
		t.Errorf("cursor = %d, want 0 on an empty list", got)
	}
}

// runningInCwd's filter set is a strict SUBSET of the Reconnect tab's rows — the guarantee that makes
// bare's cwd-aware cursor always resolvable. A cross-folder session the tab lists is invisible to the
// routing predicate.
func TestRunningInCwdIsASubsetOfTheReconnectRows(t *testing.T) {
	resp := twoDirSessions()
	running := runningInCwd(resp, "/work/a", nil)
	if len(running) != 1 || running[0].Name != "in-a" {
		t.Fatalf("runningInCwd(/work/a) = %v, want only in-a", running)
	}
	rows := rowNames(buildSessionRows(resp, nil))
	for _, v := range running {
		if !contains(rows, v.Name) {
			t.Errorf("routing counted %q, which the Reconnect tab does not list %v", v.Name, rows)
		}
	}
	if !contains(rows, "in-b") {
		t.Errorf("Reconnect rows = %v, want the cross-folder in-b listed (the tab is not cwd-scoped)", rows)
	}
}

// --- the picker's outcomes and their effects ---

// Esc/Ctrl+C close the program doing nothing on either tab: nothing started, nothing opened, exit 0.
func TestPickerEscAndCtrlCDoNothing(t *testing.T) {
	for _, key := range []string{"esc", "ctrl+c"} {
		t.Run(key, func(t *testing.T) {
			client := &fakeClient{listResp: twoSessions(), cwds: []string{"KubeCoder"}, openDeliverable: true}
			var attached []string
			d, _, _ := baseDeps(client, &attached, true, key)

			if code := Connect(d, ConnectAuto); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if len(attached) != 0 || client.startCalls != 0 || len(client.openCalls) != 0 {
				t.Errorf("attached=%v startCalls=%d openCalls=%v, want all empty", attached, client.startCalls, client.openCalls)
			}
		})
	}
}

// WK-04: a RunPicker construction/runtime failure (NOT a clean Esc) degrades to a create in the
// launch target with a VISIBLE stderr warning rather than dead-ending — on both entries.
func TestPickerRunnerErrorDegradesToACreate(t *testing.T) {
	for _, mode := range []struct {
		name string
		mode ConnectMode
	}{{"bare", ConnectAuto}, {"--ui", ConnectUI}} {
		t.Run(mode.name, func(t *testing.T) {
			client := &fakeClient{
				listResp:  twoSessions(),
				cwds:      []string{"KubeCoder"},
				startResp: contracts.SessionOpResult{Name: "claude-9"},
			}
			var attached []string
			d, _, errb := baseDeps(client, &attached, true)
			d.RunPicker = func(tea.Model) (tea.Model, error) { return nil, fmt.Errorf("tty exploded") }

			if code := Connect(d, mode.mode); code != 0 {
				t.Fatalf("exit = %d, want 0 (a picker error degrades to a create)", code)
			}
			if len(client.startCwds) != 1 || client.startCwds[0] != testPwd {
				t.Fatalf("start cwds = %v, want [%q]", client.startCwds, testPwd)
			}
			if !strings.Contains(errb.String(), "warning") || !strings.Contains(errb.String(), "tty exploded") {
				t.Errorf("stderr = %q, want a visible warning naming the picker error", errb.String())
			}
		})
	}
}

// Every external effect happens only AFTER the program has quit and restored the terminal — the
// attach exec replaces the process image, so it must never run inside the alternate screen. The
// runner samples the Start/Open/Attach seams as it hands the model back; all must still be untouched
// there and have run by the time Connect returns.
func TestEffectsRunOnlyAfterTheProgramReturned(t *testing.T) {
	t.Run("open an existing session", func(t *testing.T) {
		client := &fakeClient{listResp: twoSessions(), cwds: []string{"KubeCoder"}}
		var attached []string
		var out, errb bytes.Buffer
		opensDuring, attachesDuring := -1, -1
		d := Deps{
			Pwd:    testPwd,
			Client: client,
			RunPicker: func(m tea.Model) (tea.Model, error) {
				final, err := scriptedRunner("enter")(m)
				opensDuring, attachesDuring = len(client.openCalls), len(attached)
				return final, err
			},
			Out:           &out,
			Err:           &errb,
			Attach:        recordAttach(&attached, nil),
			IsTTY:         func() bool { return true },
			AttachedNames: func() map[string]bool { return nil },
		}
		if code := Connect(d, ConnectAuto); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if opensDuring != 0 || attachesDuring != 0 {
			t.Errorf("while the program was running: %d opens, %d attaches; want 0 and 0", opensDuring, attachesDuring)
		}
		if len(attached) != 1 || attached[0] != "b" {
			t.Errorf("attached = %v, want [b] once the program returned", attached)
		}
	})

	t.Run("create through the New tab", func(t *testing.T) {
		client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
		var attached []string
		var out, errb bytes.Buffer
		startsDuring, attachesDuring := -1, -1
		d := Deps{
			Pwd:    "/work/Other",
			Client: client,
			RunPicker: func(m tea.Model) (tea.Model, error) {
				final, err := scriptedRunner("enter")(m)
				startsDuring, attachesDuring = client.startCalls, len(attached)
				return final, err
			},
			Out:           &out,
			Err:           &errb,
			Attach:        recordAttach(&attached, nil),
			IsTTY:         func() bool { return true },
			AttachedNames: func() map[string]bool { return nil },
		}
		if code := Connect(d, ConnectUI); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if startsDuring != 0 || attachesDuring != 0 {
			t.Errorf("while the program was running: %d starts, %d attaches; want 0 and 0", startsDuring, attachesDuring)
		}
		if len(client.startCwds) != 1 || client.startCwds[0] != "KubeCoder" {
			t.Errorf("start cwds = %v, want [KubeCoder] once the program returned", client.startCwds)
		}
	})
}

// --- the create/open tails (unchanged by the rework) ---

// A Start failure is a loud non-zero exit with nothing attached.
func TestStartErrorFailsLoudly(t *testing.T) {
	client := &fakeClient{startErr: fmt.Errorf("did not survive")}
	var attached []string
	d, _, errb := baseDeps(client, &attached, false)
	if code := Connect(d, ConnectNew); code == 0 {
		t.Fatalf("exit = %d, want non-zero", code)
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none", attached)
	}
	if !strings.Contains(errb.String(), "did not survive") {
		t.Errorf("stderr = %q, want the start error", errb.String())
	}
}

// A Start that succeeds but whose attach exec fails is still a non-zero exit. Scoped to a TERMINAL:
// the attach seam is only ever reached with one, so this is where a genuine exec failure (tmux not on
// PATH) lives. Without a terminal there is no exec to fail — see TestNoTTYCreateNeverAttaches.
func TestStartExecErrorFailsLoudly(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-3"}}
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:    testPwd,
		Client: client,
		Out:    &out,
		Err:    &errb,
		Attach: func(string) error { return fmt.Errorf("exec failed") },
		IsTTY:  func() bool { return true },
	}
	if code := Connect(d, ConnectNew); code == 0 {
		t.Fatalf("exit = %d, want non-zero", code)
	}
}

// TS-09-01/02: create with a subscriber present confirms and does NOT attach; with none it falls
// back to an in-place attach and prints no confirmation.
func TestCreateTransportBranching(t *testing.T) {
	t.Run("deliverable confirms, no attach", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
		var attached []string
		d, out, _ := baseDeps(client, &attached, false)
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if !strings.Contains(out.String(), `Opening session "claude-2" in VS Code`) {
			t.Errorf("stdout = %q, want the confirmation", out.String())
		}
		if len(attached) != 0 {
			t.Errorf("attached = %v, want none", attached)
		}
	})
	// The fallback is a TERMINAL behaviour: it execs a tmux attach into the calling terminal, so it
	// only fires where there is one. The no-terminal half of this arm is TestNoTTYCreateNeverAttaches.
	t.Run("not deliverable falls back to attach", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}}
		var attached []string
		d, out, _ := baseDeps(client, &attached, true)
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(attached) != 1 || attached[0] != "claude-2" {
			t.Errorf("attached = %v, want [claude-2]", attached)
		}
		if strings.Contains(out.String(), "Opening session") {
			t.Errorf("stdout = %q, want NO confirmation on the attach fallback", out.String())
		}
	})
}

// TS-10-01: --attach forces an in-place attach AND suppresses the emit, on every mode — a create
// posts suppressEmit=true, and an open-existing skips the signal entirely.
func TestAttachTransportOnEveryMode(t *testing.T) {
	// On a TERMINAL — `--attach` without one refuses before the create (TestNoTTYCreateNeverAttaches).
	t.Run("--new create", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
		var attached []string
		d, out, _ := baseDeps(client, &attached, true)
		d.Transport = TransportAttach
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.startSuppress) != 1 || !client.startSuppress[0] {
			t.Errorf("startSuppress = %v, want [true]", client.startSuppress)
		}
		if len(attached) != 1 || attached[0] != "claude-2" || strings.Contains(out.String(), "Opening session") {
			t.Errorf("attached=%v stdout=%q, want an in-place attach with no confirmation", attached, out.String())
		}
	})

	t.Run("--ui open-existing (CT-21: the global entry point)", func(t *testing.T) {
		client := &fakeClient{
			listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", "/work/elsewhere", fixedNow)}},
			cwds:            []string{"KubeCoder"},
			openDeliverable: true,
		}
		var attached []string
		// --ui opens on New; right switches to Reconnect, Enter opens the only session — from a folder
		// that holds none of its own, which is the "one global entry point from any folder" case.
		d, out, _ := baseDeps(client, &attached, true, "right", "enter")
		d.Pwd = "/work/SomewhereElse"
		d.Transport = TransportAttach
		if code := Connect(d, ConnectUI); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.openCalls) != 0 {
			t.Errorf("OpenExisting = %v, want none (--attach skips the signal entirely)", client.openCalls)
		}
		if len(attached) != 1 || attached[0] != "claude" || strings.Contains(out.String(), "Opening session") {
			t.Errorf("attached=%v stdout=%q, want an in-place attach with no confirmation", attached, out.String())
		}
	})
}

// TS-10-02/03: --no-attach emits and confirms with a subscriber, and with none prints a DISTINCT
// honest line (never the false "Opening…" line, never silent) without attaching.
func TestNoAttachTransport(t *testing.T) {
	t.Run("deliverable confirms", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
		var attached []string
		d, out, _ := baseDeps(client, &attached, false)
		d.Transport = TransportNoAttach
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.startSuppress) != 1 || client.startSuppress[0] {
			t.Errorf("startSuppress = %v, want [false] (--no-attach still emits)", client.startSuppress)
		}
		if !strings.Contains(out.String(), `Opening session "claude-2" in VS Code`) || len(attached) != 0 {
			t.Errorf("stdout=%q attached=%v, want the confirmation and no attach", out.String(), attached)
		}
	})
	t.Run("no subscriber prints the honest line", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}}
		var attached []string
		d, out, _ := baseDeps(client, &attached, false)
		d.Transport = TransportNoAttach
		if code := Connect(d, ConnectNew); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(attached) != 0 {
			t.Errorf("attached = %v, want none (--no-attach never falls back)", attached)
		}
		printed := out.String()
		if strings.Contains(printed, "Opening session") {
			t.Errorf("stdout = %q, must NOT be the false `Opening…` line", printed)
		}
		if !strings.Contains(printed, "no VS Code window is listening") || !strings.Contains(printed, "Re-run") {
			t.Errorf("stdout = %q, want the distinct honest line", printed)
		}
	})
}

// TS-04-17: the extracted attach-argv builder exact-matches the target (no syscall.Exec).
func TestAttachArgvExactMatch(t *testing.T) {
	got := attachArgv("claude")
	want := []string{"tmux", "attach", "-t", "=claude"}
	if len(got) != len(want) {
		t.Fatalf("attachArgv(claude) = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("attachArgv(claude) = %v, want %v", got, want)
		}
	}
}

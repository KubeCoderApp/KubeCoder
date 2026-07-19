package sessioncli

import (
	"bytes"
	"fmt"
	"strings"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// fakeClient is a scripted localclient.Client: List/Start/OpenExisting return canned values or
// errors and record their calls. startDeliverable/openDeliverable drive the transport branching
// (subscriber present vs absent); startSuppress records the suppressEmit flag each Start received
// (the --attach path); openCalls/openErr drive the open-existing route.
type fakeClient struct {
	listResp   contracts.SessionListResponse
	listErr    error
	startResp  contracts.SessionOpResult
	startErr   error
	startCalls int
	startCwds  []string

	startDeliverable bool
	startSuppress    []bool

	openDeliverable bool
	openErr         error
	openCalls       []string

	// cwds/cwdsErr script the launch-cwd candidate fetch (mirroring listResp/listErr); cwdsCalls
	// counts the calls so a test can assert Cwds was NOT consulted under --cwd (WK-05).
	cwds      []string
	cwdsErr   error
	cwdsCalls int
}

func (f *fakeClient) List() (contracts.SessionListResponse, error) {
	return f.listResp, f.listErr
}

func (f *fakeClient) Cwds() ([]string, error) {
	f.cwdsCalls++
	return f.cwds, f.cwdsErr
}

func (f *fakeClient) Start(cwd string, suppressEmit bool) (contracts.SessionOpResult, bool, error) {
	f.startCalls++
	f.startCwds = append(f.startCwds, cwd)
	f.startSuppress = append(f.startSuppress, suppressEmit)
	return f.startResp, f.startDeliverable, f.startErr
}

func (f *fakeClient) OpenExisting(name string) (bool, error) {
	f.openCalls = append(f.openCalls, name)
	return f.openDeliverable, f.openErr
}

// recordAttach returns an Attach seam that records the requested name (and never execs).
func recordAttach(attached *[]string, err error) func(string) error {
	return func(name string) error {
		*attached = append(*attached, name)
		return err
	}
}

// scriptedRunner drives the program headlessly through Update with the scripted key strings (no
// real terminal): it feeds each key as a tea.KeyMsg, EXECUTES any command the model returns and
// feeds the resulting message back — so a view transition's candidate fetch lands exactly as Bubble
// Tea's event loop would deliver it — and stops as soon as the model quits. This is the test
// analogue of tea.NewProgram(m).Run().
//
// One program owns the whole interaction, so ONE key script drives both views: the keys after the
// "Start new session" Enter land on the launch-folder view it routed to.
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

// keyMsg builds a tea.KeyMsg for a key string ("up"/"down"/"enter"/"esc"/"k"/"j"/"ctrl+c").
func keyMsg(s string) tea.KeyMsg {
	switch s {
	case "up":
		return tea.KeyMsg{Type: tea.KeyUp}
	case "down":
		return tea.KeyMsg{Type: tea.KeyDown}
	case "enter":
		return tea.KeyMsg{Type: tea.KeyEnter}
	case "esc":
		return tea.KeyMsg{Type: tea.KeyEsc}
	case "ctrl+c":
		return tea.KeyMsg{Type: tea.KeyCtrlC}
	case "ctrl+a":
		return tea.KeyMsg{Type: tea.KeyCtrlA}
	default:
		return tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(s)}
	}
}

// testPwd is the absolute pwd the same-dir twoSessions() fixture is recorded in; baseDeps injects
// it and every buildEntries(twoSessions()) callsite passes it so both rows survive the pwd filter
// (the rendering/ordering tests need both rows).
const testPwd = "/work/proj"

// twoSessions seeds two rows in the SAME absolute dir (/work/proj): "a" (older) and "b" (newer).
// Both survive a /work/proj pwd filter, so the ordering/preselect/render tests keep their 3-entry
// [b, a, Start new] list. (The cross-directory filter test uses twoDirSessions().)
func twoSessions() contracts.SessionListResponse {
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	return contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "a", State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: older},
		{Name: "b", State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: newer},
	}}
}

// twoDirSessions seeds two rows in DISTINCT absolute dirs (/work/a and /work/b) for the
// cross-directory filter test (RE-01): a picker scoped to one dir must never offer the other.
func twoDirSessions() contracts.SessionListResponse {
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	return contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "in-a", State: contracts.SessionStateRunning, Cwd: "/work/a", LastActivityAt: older},
		{Name: "in-b", State: contracts.SessionStateRunning, Cwd: "/work/b", LastActivityAt: newer},
	}}
}

// baseDeps builds Deps with the given client + a scripted picker runner, recording attaches and
// capturing stdout/stderr, scoped to the same-dir twoSessions() pwd (testPwd) so both rows survive
// the filter.
func baseDeps(client *fakeClient, attached *[]string, tty bool, keys ...string) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:           testPwd,
		Client:        client,
		RunPicker:     scriptedRunner(keys...),
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(attached, nil),
		IsTTY:         func() bool { return tty },
		AttachedNames: func() map[string]bool { return nil },
	}
	return d, &out, &errb
}

// TS-04-01/04: ordered [b,a,Start new session], first (b) pre-selected, Enter -> attach b.
func TestPickerFirstPreselectedEnterAttaches(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "enter")
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "b" {
		t.Fatalf("attached = %v, want [b] (most-recent pre-selected)", attached)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0", client.startCalls)
	}
}

// TS-04-03: Down then Enter -> attach a (cursor clamps at len-1).
func TestPickerDownThenEnter(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "down", "enter")
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "a" {
		t.Fatalf("attached = %v, want [a]", attached)
	}
}

// TS-04-05: Down to the last ("Start new session") then Enter -> Start then attach the returned name.
func TestPickerStartNewLast(t *testing.T) {
	client := &fakeClient{listResp: twoSessions(), startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	// entries: [b, a, Start new session] => Down, Down lands on the last row.
	d, _, _ := baseDeps(client, &attached, true, "down", "down", "enter")
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if client.startCalls != 1 {
		t.Fatalf("Start called %d times, want 1", client.startCalls)
	}
	if len(attached) != 1 || attached[0] != "claude-2" {
		t.Fatalf("attached = %v, want [claude-2]", attached)
	}
}

// TS-04-02/06: no sessions -> ["Exit","Start new session"], Exit pre-selected, Enter -> no-op exit 0.
func TestPickerEmptyExitPreselected(t *testing.T) {
	client := &fakeClient{listResp: contracts.SessionListResponse{}}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "enter")
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none", attached)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0", client.startCalls)
	}
	// The pre-selected (cursor 0) row must be Exit.
	entries := buildEntries(client.listResp, testPwd, nil)
	if entries[0].label != exitLabel || entries[0].action != actionExit {
		t.Fatalf("entries[0] = %+v, want the pre-selected %q", entries[0], exitLabel)
	}
}

// TS-04-07: Esc exits without attaching.
func TestPickerEsc(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "esc")
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 0 || client.startCalls != 0 {
		t.Fatalf("attached = %v, startCalls = %d, want none", attached, client.startCalls)
	}
}

// TS-04-07: ctrl+c exits without attaching (same decision as Esc).
func TestPickerCtrlC(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "ctrl+c")
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 0 || client.startCalls != 0 {
		t.Fatalf("attached = %v, startCalls = %d, want none", attached, client.startCalls)
	}
}

// TS-04-13: no TTY -> print the list (name + hint) and exit non-zero, no attach, no tea.Program.
func TestPickerNoTTYPrints(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	var out, errb bytes.Buffer
	// RunPicker is set to a runner that fails the test loudly if the no-TTY path ever calls it.
	d := Deps{
		Pwd:    testPwd,
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			t.Fatal("RunPicker must NOT be called without a TTY")
			return nil, nil
		},
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return false },
		AttachedNames: func() map[string]bool { return nil },
	}
	if code := Reconnect(d); code == 0 {
		t.Fatalf("exit = %d, want non-zero (no TTY)", code)
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none", attached)
	}
	printed := out.String()
	if !strings.Contains(printed, "b\t") || !strings.Contains(printed, "a\t") {
		t.Fatalf("no-TTY output %q must list the sessions with hints", printed)
	}
}

// TS-04-14: client.List error -> stderr + exit non-zero, no attach.
func TestPickerListError(t *testing.T) {
	client := &fakeClient{listErr: fmt.Errorf("worker down")}
	var attached []string
	d, _, errb := baseDeps(client, &attached, true)
	if code := Reconnect(d); code == 0 {
		t.Fatalf("exit = %d, want non-zero", code)
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none", attached)
	}
	if !strings.Contains(errb.String(), "worker down") {
		t.Errorf("stderr = %q, want the client error", errb.String())
	}
}

// TS-04-13: no-TTY empty list -> prints the (Exit/Start) rows, exit non-zero, no attach.
func TestPickerNoTTYEmpty(t *testing.T) {
	client := &fakeClient{listResp: contracts.SessionListResponse{}}
	var attached []string
	d, out, _ := baseDeps(client, &attached, false)
	if code := Reconnect(d); code == 0 {
		t.Fatalf("exit = %d, want non-zero", code)
	}
	if len(attached) != 0 || client.startCalls != 0 {
		t.Fatalf("attached = %v, startCalls = %d, want none", attached, client.startCalls)
	}
	if !strings.Contains(out.String(), startNewLabel) {
		t.Errorf("no-TTY empty output %q should still list the Start row", out.String())
	}
}

// --- TS-04-16: the direct "Start a new session" mode (regression guard) ---

// Start -> attach the returned name.
func TestStartSessionAttaches(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-3"}}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true)
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "claude-3" {
		t.Fatalf("attached = %v, want [claude-3]", attached)
	}
}

// Start error -> stderr + exit non-zero, no exec.
func TestStartSessionStartError(t *testing.T) {
	client := &fakeClient{startErr: fmt.Errorf("did not survive")}
	var attached []string
	d, _, errb := baseDeps(client, &attached, true)
	if code := StartSession(d); code == 0 {
		t.Fatalf("exit = %d, want non-zero", code)
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none", attached)
	}
	if !strings.Contains(errb.String(), "did not survive") {
		t.Errorf("stderr = %q, want the start error", errb.String())
	}
}

// Start ok but exec error -> exit non-zero.
func TestStartSessionExecError(t *testing.T) {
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
	if code := StartSession(d); code == 0 {
		t.Fatalf("exit = %d, want non-zero", code)
	}
}

// TS-04-17: the extracted attach-argv builder exact-matches the target (mirrors TS-01-02 for the
// attach site — no syscall.Exec).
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

// --- slice 025: cwd-scoped picker (WK-07/08/11, RE-01/02/06, V-TUI) ---

// TS-07-01 (WK-07/RE-01): the picker scoped to /work/a offers ONLY the /work/a session; the
// /work/b session is NEVER listed (the cross-directory filter).
func TestPickerFiltersToPwd(t *testing.T) {
	client := &fakeClient{listResp: twoDirSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "enter")
	d.Pwd = "/work/a"
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	// cursor 0 is the only session in /work/a -> attaches in-a; in-b is never reachable.
	if len(attached) != 1 || attached[0] != "in-a" {
		t.Fatalf("attached = %v, want [in-a] (only the /work/a session offered)", attached)
	}
	// Confirm buildEntries directly: only the in-a row + the synthetic Start-new survive.
	entries := buildEntries(twoDirSessions(), "/work/a", nil)
	for _, e := range entries {
		if e.label == "in-b" || e.target == "in-b" {
			t.Errorf("buildEntries(/work/a) offered the /work/b session: %+v", e)
		}
	}
	if len(entries) != 2 || entries[0].label != "in-a" || entries[1].label != startNewLabel {
		t.Errorf("entries = %+v, want [in-a, Start new]", entries)
	}
}

// TS-07-02 (RE-02): /work itself is a valid, matchable cwd.
func TestPickerMatchesWorkRoot(t *testing.T) {
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "at-work", State: contracts.SessionStateRunning, Cwd: "/work", LastActivityAt: time.Now()},
	}}
	entries := buildEntries(resp, "/work", nil)
	if len(entries) != 2 || entries[0].label != "at-work" {
		t.Fatalf("entries = %+v, want the /work session offered (RE-02)", entries)
	}
}

// TS-07-03 (RE-06): a /home/me cwd matches verbatim (a cwd outside /work is offered).
func TestPickerMatchesNonWorkCwd(t *testing.T) {
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "at-home", State: contracts.SessionStateRunning, Cwd: "/home/me", LastActivityAt: time.Now()},
	}}
	entries := buildEntries(resp, "/home/me", nil)
	if len(entries) != 2 || entries[0].label != "at-home" {
		t.Fatalf("entries = %+v, want the /home/me session offered (RE-06)", entries)
	}
}

// TS-07-04 (WK-08): "Start new session" starts in the TUI's pwd, then attaches the returned name.
func TestPickerStartNewPostsPwd(t *testing.T) {
	client := &fakeClient{listResp: twoSessions(), startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	// entries: [b, a, Start new]; Down, Down lands on the synthetic Start-new row.
	d, _, _ := baseDeps(client, &attached, true, "down", "down", "enter")
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != testPwd {
		t.Fatalf("start cwds = %v, want [%q] (start in the TUI's pwd)", client.startCwds, testPwd)
	}
	if len(attached) != 1 || attached[0] != "claude-2" {
		t.Fatalf("attached = %v, want [claude-2]", attached)
	}
}

// TS-07-05 (WK-08): the direct start-session mode starts in the TUI's pwd.
func TestStartSessionPostsPwd(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-3"}}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true)
	d.Pwd = "/work/DesignAssistant"
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "/work/DesignAssistant" {
		t.Fatalf("start cwds = %v, want [/work/DesignAssistant]", client.startCwds)
	}
}

// TS-07-06 (WK-07/RE-01): the no-TTY fallback applies the SAME pwd filter — only the /work/a
// session is printed.
func TestPickerNoTTYFiltersToPwd(t *testing.T) {
	client := &fakeClient{listResp: twoDirSessions()}
	var attached []string
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:    "/work/a",
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			t.Fatal("RunPicker must NOT be called without a TTY")
			return nil, nil
		},
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return false },
		AttachedNames: func() map[string]bool { return nil },
	}
	if code := Reconnect(d); code == 0 {
		t.Fatalf("exit = %d, want non-zero (no TTY)", code)
	}
	printed := out.String()
	if !strings.Contains(printed, "in-a") {
		t.Errorf("no-TTY output %q must list the /work/a session", printed)
	}
	if strings.Contains(printed, "in-b") {
		t.Errorf("no-TTY output %q must NOT list the /work/b session (filtered)", printed)
	}
}

// --- slice 067: hide already-attached sessions from the reconnect picker (Task 1 / WK-01, TS-01) ---

// TS-01-01: a cwd-scoped session reported attached by the AttachedNames seam is hidden from the
// picker — with b attached, only a survives, so a single Enter attaches a (not b).
func TestPickerHidesAttachedSession(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()} // a (older), b (newer), both in testPwd
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "enter")
	d.AttachedNames = func() map[string]bool { return map[string]bool{"b": true} }
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	// b is attached -> hidden; the surviving cwd list is [a, Start new], cursor 0 = a.
	if len(attached) != 1 || attached[0] != "a" {
		t.Fatalf("attached = %v, want [a] (b hidden as already-attached)", attached)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0", client.startCalls)
	}
}

// TS-01-02: the no-TTY print-list branch applies the SAME filter — the attached session is omitted
// while the non-attached one is still printed (and the branch still exits non-zero).
func TestPickerNoTTYHidesAttachedSession(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:    testPwd,
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			t.Fatal("RunPicker must NOT be called without a TTY")
			return nil, nil
		},
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return false },
		AttachedNames: func() map[string]bool { return map[string]bool{"b": true} },
	}
	if code := Reconnect(d); code == 0 {
		t.Fatalf("exit = %d, want non-zero (no TTY)", code)
	}
	printed := out.String()
	if strings.Contains(printed, "b\t") {
		t.Errorf("no-TTY output %q must NOT list the attached session b", printed)
	}
	if !strings.Contains(printed, "a\t") {
		t.Errorf("no-TTY output %q must still list the non-attached session a", printed)
	}
}

// TS-01-04: when every cwd-scoped session is attached the filtered list is empty and falls through
// to the ["Exit","Start new session"] fallback (no dead-end); Exit is pre-selected so Enter is a
// no-op exit 0 with no attach and no create.
func TestPickerAllAttachedDoesNotDeadEnd(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "enter")
	d.AttachedNames = func() map[string]bool { return map[string]bool{"a": true, "b": true} }
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 0 || client.startCalls != 0 {
		t.Fatalf("attached=%v startCalls=%d, want none (Exit fallback, no dead-end)", attached, client.startCalls)
	}
}

// TS-07-07 (V-TUI): an empty pwd (os.Getwd failed) fails loudly in Reconnect — exit 1, a stderr
// message, and NO localhost start posted.
func TestReconnectEmptyPwdFailsLoudly(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, errb := baseDeps(client, &attached, true, "enter")
	d.Pwd = ""
	if code := Reconnect(d); code != 1 {
		t.Fatalf("exit = %d, want 1 (empty pwd is fatal)", code)
	}
	if !strings.Contains(errb.String(), "cannot determine working directory") {
		t.Errorf("stderr = %q, want the empty-pwd message", errb.String())
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0 (never start with an empty cwd)", client.startCalls)
	}
	if len(attached) != 0 {
		t.Errorf("attached = %v, want none", attached)
	}
}

// TS-07-07 (V-TUI): the SAME guard must fire in StartSession — it is NOT protected by Reconnect's
// guard.
func TestStartSessionEmptyPwdFailsLoudly(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude"}}
	var attached []string
	d, _, errb := baseDeps(client, &attached, true)
	d.Pwd = ""
	if code := StartSession(d); code != 1 {
		t.Fatalf("exit = %d, want 1 (empty pwd is fatal)", code)
	}
	if !strings.Contains(errb.String(), "cannot determine working directory") {
		t.Errorf("stderr = %q, want the empty-pwd message", errb.String())
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0", client.startCalls)
	}
}

// --- slice 047: smart default (TS-08), transport branching (TS-09), overrides (TS-10) ---

// runningView is a RUNNING SessionView in cwd (a smart-default count keys on running-in-cwd).
func runningView(name, cwd string, at time.Time) contracts.SessionView {
	return contracts.SessionView{Name: name, State: contracts.SessionStateRunning, Cwd: cwd, LastActivityAt: at}
}

// stoppedView is a STOPPED SessionView in cwd (it must count as 0 for the smart default, Q1).
func stoppedView(name, cwd string, at time.Time) contracts.SessionView {
	return contracts.SessionView{Name: name, State: contracts.SessionStateStopped, Cwd: cwd, LastActivityAt: at}
}

// smartDeps builds Deps for the smart-default tests (a TTY so a >=2 case can run the picker), with
// the given transport.
func smartDeps(client *fakeClient, attached *[]string, transport Transport, keys ...string) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:           testPwd,
		Client:        client,
		Transport:     transport,
		RunPicker:     scriptedRunner(keys...),
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(attached, nil),
		IsTTY:         func() bool { return true },
		AttachedNames: func() map[string]bool { return nil },
	}
	return d, &out, &errb
}

// TS-08-01: 0 RUNNING in-cwd (incl. a lone STOPPED in-cwd) -> create fresh (Client.Start called).
func TestSmartDefaultZeroRunningCreates(t *testing.T) {
	at := time.Now()
	client := &fakeClient{
		listResp:  contracts.SessionListResponse{Sessions: []contracts.SessionView{stoppedView("claude", testPwd, at)}},
		startResp: contracts.SessionOpResult{Name: "claude-2"},
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto)
	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if client.startCalls != 1 {
		t.Errorf("Start called %d times, want 1 (a lone stopped in-cwd session counts as 0)", client.startCalls)
	}
	if len(client.openCalls) != 0 {
		t.Errorf("OpenExisting called %v, want none (0-running -> create, never auto-open a dead session)", client.openCalls)
	}
}

// TS-08-02: exactly 1 RUNNING in-cwd -> open that one via OpenExisting (no picker, no create).
func TestSmartDefaultOneRunningOpens(t *testing.T) {
	at := time.Now()
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, at)}},
		openDeliverable: true, // a subscriber is present -> signal-and-confirm, no attach
	}
	var attached []string
	d, out, _ := smartDeps(client, &attached, TransportAuto)
	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "claude" {
		t.Errorf("OpenExisting calls = %v, want [claude]", client.openCalls)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0 (exactly-1 opens, never creates)", client.startCalls)
	}
	if !strings.Contains(out.String(), "Opening session \"claude\" in VS Code") {
		t.Errorf("stdout = %q, want the VS Code confirmation", out.String())
	}
}

// reviewer Minor 2 (Q1 / WK-05): bare `kc session --cwd <path>` with EXACTLY ONE running in-cwd
// session OPENS that session — no create happens — so --cwd is inert. Locks that --cwd applies only
// to a create: the existing session is opened, Start is never reached, and Cwds() is never consulted.
func TestSmartDefaultOneRunningCwdInert(t *testing.T) {
	at := time.Now()
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, at)}},
		openDeliverable: true,
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto)
	d.LaunchCwdSet = true
	d.LaunchCwd = "/some/forced/path"

	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "claude" {
		t.Errorf("OpenExisting calls = %v, want [claude] (the single existing session is opened)", client.openCalls)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0 (no create -> --cwd is inert on the open path)", client.startCalls)
	}
	if client.cwdsCalls != 0 {
		t.Errorf("Cwds called %d times, want 0 (the open path never resolves a launch cwd)", client.cwdsCalls)
	}
}

// TS-08-03: >=2 RUNNING in-cwd -> the reconnect picker runs (cwd-scoped).
func TestSmartDefaultTwoOrMorePicker(t *testing.T) {
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("a", testPwd, older), runningView("b", testPwd, newer)}},
		openDeliverable: true,
	}
	var attached []string
	// entries: [b, a, Start new]; Enter on b -> OpenExisting(b).
	d, _, _ := smartDeps(client, &attached, TransportAuto, "enter")
	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "b" {
		t.Errorf("OpenExisting calls = %v, want [b] (the picker ran and Enter chose b)", client.openCalls)
	}
}

// TS-08-04: 1 running in ANOTHER cwd + 0 in the calling cwd -> create fresh (cwd-scoped count).
func TestSmartDefaultCrossCwdNotCounted(t *testing.T) {
	at := time.Now()
	client := &fakeClient{
		listResp:  contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("elsewhere", "/work/other", at)}},
		startResp: contracts.SessionOpResult{Name: "claude"},
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto)
	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if client.startCalls != 1 {
		t.Errorf("Start called %d times, want 1 (the cross-cwd running session is not counted)", client.startCalls)
	}
	if len(client.openCalls) != 0 {
		t.Errorf("OpenExisting calls = %v, want none", client.openCalls)
	}
}

// TS-08-05: `session create` always creates regardless of in-cwd sessions.
func TestSessionCreateAlwaysCreates(t *testing.T) {
	at := time.Now()
	client := &fakeClient{
		listResp:  contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, at), runningView("claude-2", testPwd, at)}},
		startResp: contracts.SessionOpResult{Name: "claude-3"},
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto)
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if client.startCalls != 1 || len(client.openCalls) != 0 {
		t.Errorf("create: startCalls=%d openCalls=%v, want 1 start / 0 open (no smart default)", client.startCalls, client.openCalls)
	}
}

// TS-08-06: `session reconnect` always shows the picker for 0/1/many in-cwd sessions.
func TestSessionReconnectAlwaysPicker(t *testing.T) {
	at := time.Now()
	// Exactly one running in-cwd: the smart default would auto-open, but reconnect must run the
	// picker. With the cwd-scoped picker over a single session, Enter chooses it (OpenExisting).
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, at)}},
		openDeliverable: true,
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto, "enter")
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "claude" {
		t.Errorf("reconnect OpenExisting = %v, want [claude] (picker ran, not the 1-running auto-open)", client.openCalls)
	}
}

// TS-08-07 (V-TUI): the smart default fails loudly on an empty Pwd — exit 1, a stderr message, and
// NO List/Start/OpenExisting call.
func TestSmartDefaultEmptyPwdFailsLoud(t *testing.T) {
	client := &fakeClient{}
	var attached []string
	d, _, errb := smartDeps(client, &attached, TransportAuto)
	d.Pwd = ""
	if code := SmartSession(d); code != 1 {
		t.Fatalf("exit = %d, want 1 (empty pwd is fatal)", code)
	}
	if !strings.Contains(errb.String(), "cannot determine working directory") {
		t.Errorf("stderr = %q, want the empty-pwd message", errb.String())
	}
	if client.startCalls != 0 || len(client.openCalls) != 0 {
		t.Errorf("startCalls=%d openCalls=%v, want zero (never list/start/open with an empty pwd)", client.startCalls, client.openCalls)
	}
}

// --- slice 087 / #139 (CT-13): the smart default EXCLUDES already-attached sessions ---
//
// Slice 067 hid attached sessions from the reconnect picker only; the smart default still counted
// them and auto-opened a lone one, mirroring it into a second tmux client rather than giving it an
// independent view: both clients share ONE window, which tmux resizes to fit the newly-attached
// client under its default `window-size latest`, reflowing the terminal already in the session.
// runningInCwd now applies the picker's attached filter, full stop: 0 unattached -> create fresh;
// exactly 1 -> open it; >=2 -> the picker.

// countingAttached returns an AttachedNames seam reporting `names` as attached and counting its
// calls, so a test can assert the seam is queried exactly ONCE per invocation (the smart default
// must not fire a second tmux query on the arm that then enters the picker).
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

// noPicker is a RunPicker seam that fails the test if the picker is ever constructed — used by the
// arms that must auto-open or create WITHOUT a picker (a bare scriptedRunner() with no keys would
// silently return an unchosen model and pass).
func noPicker(t *testing.T, why string) func(tea.Model) (tea.Model, error) {
	return func(tea.Model) (tea.Model, error) {
		t.Helper()
		t.Fatalf("RunPicker must NOT be called: %s", why)
		return nil, nil
	}
}

// CT-13: a lone RUNNING in-cwd session that is NOT attached still auto-opens — the #139 filter must
// leave today's routing alone. Covers all three "hides nothing" shapes of the seam: a nil map (the
// documented Deps.AttachedNames contract), an EMPTY set (what the production seam degrades to on ANY
// tmux-query error — attachedTmuxSessions, seams.go, the deliberate fail-open direction), and a
// non-empty set naming an unrelated session.
func TestSmartDefaultLoneUnattachedStillOpens(t *testing.T) {
	cases := []struct {
		name     string
		attached map[string]bool
	}{
		{"nil map hides nothing", nil},
		{"empty set (the tmux-query-error degradation)", map[string]bool{}},
		{"only an unrelated session attached", map[string]bool{"elsewhere": true}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			client := &fakeClient{
				listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, time.Now())}},
				openDeliverable: true,
			}
			var attached []string
			d, _, _ := smartDeps(client, &attached, TransportAuto)
			d.AttachedNames = func() map[string]bool { return tc.attached }
			d.RunPicker = noPicker(t, "exactly one unattached running in-cwd session auto-opens")

			if code := SmartSession(d); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if len(client.openCalls) != 1 || client.openCalls[0] != "claude" {
				t.Errorf("OpenExisting = %v, want [claude] (an unattached lone session still auto-opens)", client.openCalls)
			}
			if client.startCalls != 0 {
				t.Errorf("Start called %d times, want 0 (nothing is hidden -> no create)", client.startCalls)
			}
		})
	}
}

// CT-13, the #139 fix itself: a lone RUNNING in-cwd session that ALREADY has a tmux client attached
// is excluded from the count -> 0 unattached -> create fresh. It must NOT open/attach the existing
// session (that is the second-client mirror the card reports).
func TestSmartDefaultLoneAttachedCreatesFresh(t *testing.T) {
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, time.Now())}},
		startResp:       contracts.SessionOpResult{Name: "claude-2"},
		openDeliverable: true,
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto)
	d.AttachedNames = func() map[string]bool { return map[string]bool{"claude": true} }
	d.RunPicker = noPicker(t, "0 unattached in-cwd sessions creates fresh, it does not pick")

	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if client.startCalls != 1 {
		t.Errorf("Start called %d times, want 1 (the lone in-cwd session is attached -> create fresh)", client.startCalls)
	}
	if len(client.openCalls) != 0 {
		t.Errorf("OpenExisting = %v, want none (#139: never mirror an attached session into a second client)", client.openCalls)
	}
	if len(attached) != 0 && attached[0] == "claude" {
		t.Errorf("attached = %v, want no in-place attach of the already-attached claude", attached)
	}
}

// CT-13: 2 running in-cwd with 1 attached leaves EXACTLY ONE unattached -> auto-open THAT one, not
// the picker. This is the arm a partial fix (special-casing only the 1-session count) gets wrong.
func TestSmartDefaultOneOfTwoAttachedOpensTheUnattached(t *testing.T) {
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("a", testPwd, older), runningView("b", testPwd, newer)}},
		openDeliverable: true,
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto)
	d.AttachedNames = func() map[string]bool { return map[string]bool{"b": true} }
	d.RunPicker = noPicker(t, "filtering the attached b leaves exactly one unattached session to auto-open")

	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "a" {
		t.Errorf("OpenExisting = %v, want [a] (b is attached -> a is the lone unattached session)", client.openCalls)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0 (one unattached session -> open, never create)", client.startCalls)
	}
}

// CT-13, the qa_log A3 full-mirror case: when EVERY running in-cwd session is attached the filtered
// count is 0 and the smart default creates fresh — no picker. Intended, and exactly what the picker
// would have offered anyway (an all-attached picker holds only Exit / Start new session).
func TestSmartDefaultAllAttachedCreatesFresh(t *testing.T) {
	client := &fakeClient{
		listResp:  twoSessions(), // a + b, both RUNNING in testPwd
		startResp: contracts.SessionOpResult{Name: "claude-3"},
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto)
	d.AttachedNames = func() map[string]bool { return map[string]bool{"a": true, "b": true} }
	d.RunPicker = noPicker(t, "every running in-cwd session is attached -> 0 unattached -> create fresh")

	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if client.startCalls != 1 {
		t.Errorf("Start called %d times, want 1 (all attached -> filtered count 0 -> create fresh)", client.startCalls)
	}
	if len(client.openCalls) != 0 {
		t.Errorf("OpenExisting = %v, want none", client.openCalls)
	}
}

// CT-13: 3 running in-cwd with 1 attached leaves >=2 unattached -> the reconnect picker. The picker
// receives the SAME attached set, so the hidden session is absent from its list too: the entries are
// [mid, old, Start new] (most-recent-first among the survivors) and Enter picks mid, never the
// newer-but-attached one.
func TestSmartDefaultTwoUnattachedRunsPicker(t *testing.T) {
	old := time.Date(2026, 6, 19, 8, 0, 0, 0, time.UTC)
	mid := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	recent := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	client := &fakeClient{
		listResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
			runningView("old", testPwd, old),
			runningView("mid", testPwd, mid),
			runningView("recent", testPwd, recent),
		}},
		openDeliverable: true,
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto, "enter")
	d.AttachedNames = func() map[string]bool { return map[string]bool{"recent": true} }

	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "mid" {
		t.Errorf("OpenExisting = %v, want [mid] (>=2 unattached -> picker; the attached `recent` is hidden from it too)", client.openCalls)
	}
}

// CT-13 / requirement 3: the attached-set is queried EXACTLY ONCE per invocation on every arm —
// including the >=2 arm that then enters the picker, which reads the caller's set rather than
// re-querying tmux itself.
func TestSmartDefaultQueriesAttachedNamesOnce(t *testing.T) {
	at := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	cases := []struct {
		arm  string
		resp contracts.SessionListResponse
		keys []string
	}{
		{"0 unattached -> create", contracts.SessionListResponse{Sessions: []contracts.SessionView{stoppedView("claude", testPwd, at)}}, nil},
		{"exactly 1 -> open", contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, at)}}, nil},
		{">=2 -> picker", contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("a", testPwd, older), runningView("b", testPwd, at)}}, []string{"enter"}},
	}
	for _, tc := range cases {
		t.Run(tc.arm, func(t *testing.T) {
			client := &fakeClient{listResp: tc.resp, startResp: contracts.SessionOpResult{Name: "claude-2"}, openDeliverable: true}
			var attached []string
			var calls int
			d, _, _ := smartDeps(client, &attached, TransportAuto, tc.keys...)
			d.AttachedNames = countingAttached(&calls)

			if code := SmartSession(d); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if calls != 1 {
				t.Errorf("AttachedNames called %d times, want exactly 1 (one tmux query per invocation)", calls)
			}
		})
	}
}

// CT-13 / requirement 4: the attached filter is ADDITIONAL to the pre-existing filters, never a
// replacement. A STOPPED in-cwd session still counts as 0 whether or not it is attached (Q1/D082 —
// never auto-open a dead session), and a headless in-cwd session stays excluded (isHeadless), so the
// lone RUNNING unattached interactive session is what the routing sees.
func TestSmartDefaultAttachedFilterIsAdditive(t *testing.T) {
	at := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)

	t.Run("a stopped attached session + a headless one are ignored; the lone running one opens", func(t *testing.T) {
		client := &fakeClient{
			listResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
				stoppedView("dead", testPwd, at),
				{Name: "driven", Mode: contracts.SessionModeHeadless, State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: at},
				runningView("claude", testPwd, at),
			}},
			openDeliverable: true,
		}
		var attached []string
		d, _, _ := smartDeps(client, &attached, TransportAuto)
		// Both the dead and the headless row are reported attached: neither may re-enter the count,
		// and neither may displace the lone running unattached session's auto-open.
		d.AttachedNames = func() map[string]bool { return map[string]bool{"dead": true, "driven": true} }
		d.RunPicker = noPicker(t, "stopped + headless rows never count -> exactly one running unattached session")

		if code := SmartSession(d); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.openCalls) != 1 || client.openCalls[0] != "claude" {
			t.Errorf("OpenExisting = %v, want [claude] (only the running interactive unattached session counts)", client.openCalls)
		}
	})

	t.Run("a stopped attached session alone still counts as 0 -> create fresh", func(t *testing.T) {
		client := &fakeClient{
			listResp:  contracts.SessionListResponse{Sessions: []contracts.SessionView{stoppedView("dead", testPwd, at)}},
			startResp: contracts.SessionOpResult{Name: "claude-2"},
		}
		var attached []string
		d, _, _ := smartDeps(client, &attached, TransportAuto)
		d.AttachedNames = func() map[string]bool { return map[string]bool{"dead": true} }
		d.RunPicker = noPicker(t, "a lone stopped session counts as 0 -> create fresh")

		if code := SmartSession(d); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if client.startCalls != 1 || len(client.openCalls) != 0 {
			t.Errorf("startCalls=%d openCalls=%v, want 1 start / 0 open (never auto-open a dead session)", client.startCalls, client.openCalls)
		}
	})
}

// --- TS-09: transport branching (signal vs fallback) ---

// TS-09-01: create, deliverable=true -> confirm, return 0, no attach.
func TestCreateDeliverableConfirmsNoAttach(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
	var attached []string
	d, out, _ := smartDeps(client, &attached, TransportAuto)
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "Opening session \"claude-2\" in VS Code") {
		t.Errorf("stdout = %q, want the confirmation", out.String())
	}
	if len(attached) != 0 {
		t.Errorf("attached = %v, want none (deliverable -> no in-place attach)", attached)
	}
}

// TS-09-02: create, deliverable=false -> tmux attach in place, NO confirmation.
func TestCreateNotDeliverableFallsBackAttach(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: false}
	var attached []string
	d, out, _ := smartDeps(client, &attached, TransportAuto)
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "claude-2" {
		t.Errorf("attached = %v, want [claude-2] (no subscriber -> fall back to attach)", attached)
	}
	if strings.Contains(out.String(), "Opening session") {
		t.Errorf("stdout = %q, want NO confirmation on the attach fallback", out.String())
	}
}

// TS-09-03: open-existing, deliverable=true -> confirm, return 0, no attach.
func TestOpenExistingDeliverableConfirmsNoAttach(t *testing.T) {
	at := time.Now()
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, at)}},
		openDeliverable: true,
	}
	var attached []string
	d, out, _ := smartDeps(client, &attached, TransportAuto)
	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "Opening session \"claude\" in VS Code") {
		t.Errorf("stdout = %q, want the confirmation", out.String())
	}
	if len(attached) != 0 {
		t.Errorf("attached = %v, want none", attached)
	}
}

// TS-09-04: open-existing, deliverable=false -> tmux attach fallback.
func TestOpenExistingNotDeliverableFallsBackAttach(t *testing.T) {
	at := time.Now()
	client := &fakeClient{
		listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, at)}},
		openDeliverable: false,
	}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto)
	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "claude" {
		t.Errorf("attached = %v, want [claude] (no subscriber -> fall back to attach)", attached)
	}
}

// TS-09-05: the picker, Exit/Esc chosen -> does nothing (no attach, no emit, return 0).
func TestPickerExitDoesNothing(t *testing.T) {
	client := &fakeClient{listResp: twoSessions(), openDeliverable: true}
	var attached []string
	d, _, _ := smartDeps(client, &attached, TransportAuto, "esc")
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 0 || client.startCalls != 0 || len(client.openCalls) != 0 {
		t.Errorf("attached=%v startCalls=%d openCalls=%v, want all empty on Esc", attached, client.startCalls, client.openCalls)
	}
}

// --- TS-10: transport overrides (--attach / --no-attach) ---

// --- slice 050: the launch-folder picker funnel (TS-03) ---

// folderDeps builds Deps for the create-funnel tests: a TTY, the scripted runner, and the given pwd
// (which decides pre-highlight vs the current-folder row). These tests enter through the create
// paths, so the program starts DIRECTLY on the launch-folder view and the script drives that view
// from its first key.
func folderDeps(client *fakeClient, attached *[]string, pwd string, keys ...string) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:           pwd,
		Client:        client,
		RunPicker:     scriptedRunner(keys...),
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(attached, nil),
		IsTTY:         func() bool { return true },
		AttachedNames: func() map[string]bool { return nil },
	}
	return d, &out, &errb
}

// TS-03-01 (WK-02): a TTY create with candidates, Down to a candidate + Enter -> Start receives the
// chosen candidate string verbatim, then attaches the returned name (no subscriber -> fallback).
func TestCreateFolderPickerChosenCandidateReachesStart(t *testing.T) {
	client := &fakeClient{
		cwds:      []string{"KubeCoder/worker", "KubeCoder"},
		startResp: contracts.SessionOpResult{Name: "claude-2"},
	}
	var attached []string
	// pwd not a candidate -> entries [KubeCoder/worker, KubeCoder, Current folder]; Down picks KubeCoder.
	d, _, _ := folderDeps(client, &attached, "/work/Other", "down", "enter")
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "KubeCoder" {
		t.Fatalf("start cwds = %v, want [KubeCoder] (the chosen candidate string verbatim)", client.startCwds)
	}
	if len(attached) != 1 || attached[0] != "claude-2" {
		t.Fatalf("attached = %v, want [claude-2]", attached)
	}
}

// TS-03-02 (WK-03): a single Enter on a pre-highlighted candidate (the pwd is a candidate) starts in
// that matching candidate string.
func TestCreateFolderPickerPreHighlightSingleEnter(t *testing.T) {
	client := &fakeClient{
		cwds:      []string{"KubeCoder/worker", "KubeCoder"},
		startResp: contracts.SessionOpResult{Name: "claude-2"},
	}
	var attached []string
	d, _, _ := folderDeps(client, &attached, "/work/KubeCoder/worker", "enter")
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "KubeCoder/worker" {
		t.Fatalf("start cwds = %v, want [KubeCoder/worker] (the pre-highlighted candidate)", client.startCwds)
	}
}

// TS-03-03 (WK-04): selecting the "Current folder" row starts in the ABSOLUTE pwd, not the display
// string.
func TestCreateFolderPickerCurrentFolderSendsAbsolutePwd(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	// entries [KubeCoder, Current folder (Other)]; cursor 0 -> Down lands on the current-folder row.
	d, _, _ := folderDeps(client, &attached, "/work/Other", "down", "enter")
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "/work/Other" {
		t.Fatalf("start cwds = %v, want [/work/Other] (the ABSOLUTE pwd, not the display string)", client.startCwds)
	}
}

// TS-03-04 (WK-06): empty candidates, no --cwd -> the picker is NOT run and Start receives d.Pwd.
func TestCreateEmptyCandidatesFallsBackToPwd(t *testing.T) {
	client := &fakeClient{cwds: nil, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	d := Deps{
		Pwd:    "/work/Here",
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			t.Fatal("RunPicker must NOT be called with no candidates")
			return nil, nil
		},
		Out:    &bytes.Buffer{},
		Err:    &bytes.Buffer{},
		Attach: recordAttach(&attached, nil),
		IsTTY:  func() bool { return true },
	}
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "/work/Here" {
		t.Fatalf("start cwds = %v, want [/work/Here] (pwd fallback on empty candidates)", client.startCwds)
	}
}

// TS-03-05 (Q4): a candidate-fetch error -> Start receives d.Pwd, exit 0, a VISIBLE stderr warning,
// the picker not run.
func TestCreateFetchErrorWarnsAndFallsBackToPwd(t *testing.T) {
	client := &fakeClient{cwdsErr: fmt.Errorf("discovery hiccup"), startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:    "/work/Here",
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			t.Fatal("RunPicker must NOT be called on a fetch error")
			return nil, nil
		},
		Out:    &out,
		Err:    &errb,
		Attach: recordAttach(&attached, nil),
		IsTTY:  func() bool { return true },
	}
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "/work/Here" {
		t.Fatalf("start cwds = %v, want [/work/Here] (pwd fallback on a fetch error)", client.startCwds)
	}
	if !strings.Contains(errb.String(), "discovery hiccup") || !strings.Contains(errb.String(), "warning") {
		t.Errorf("stderr = %q, want a visible warning naming the fetch error (Q4)", errb.String())
	}
}

// TS-03-06 (Q2): no TTY with candidates -> the picker is NOT run and Start receives d.Pwd.
func TestCreateNoTTYSkipsPickerCreatesInPwd(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	d := Deps{
		Pwd:    "/work/Here",
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			t.Fatal("RunPicker must NOT be called without a TTY")
			return nil, nil
		},
		Out:    &bytes.Buffer{},
		Err:    &bytes.Buffer{},
		Attach: recordAttach(&attached, nil),
		IsTTY:  func() bool { return false },
	}
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "/work/Here" {
		t.Fatalf("start cwds = %v, want [/work/Here] (no-TTY create still works, in pwd)", client.startCwds)
	}
}

// TS-03-07 (Q3): Esc in the folder picker cancels the create — no Start, exit 0.
func TestCreateFolderPickerCancel(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}}
	var attached []string
	d, _, _ := folderDeps(client, &attached, "/work/Other", "esc")
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0 (cancel)", code)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0 (Esc cancels the create)", client.startCalls)
	}
	if len(attached) != 0 {
		t.Errorf("attached = %v, want none on cancel", attached)
	}
}

// TS-04-01 (WK-04): a RunPicker ERROR in the launch-folder picker degrades to a pwd-create with a
// VISIBLE stderr warning (replaces the old treat-as-cancel behaviour) — Start IS called with d.Pwd,
// exit 0.
func TestCreateFolderPickerRunnerErrorDegradesToPwdCreate(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:    "/work/Other",
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			return nil, fmt.Errorf("tty exploded")
		},
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return true },
		AttachedNames: func() map[string]bool { return nil },
	}
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0 (a picker error degrades to a pwd-create)", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "/work/Other" {
		t.Fatalf("start cwds = %v, want [/work/Other] (pwd-create on a picker runtime error)", client.startCwds)
	}
	if len(attached) != 1 || attached[0] != "claude-2" {
		t.Fatalf("attached = %v, want [claude-2] (the degraded create still attaches)", attached)
	}
	if !strings.Contains(errb.String(), "warning") {
		t.Errorf("stderr = %q, want a visible warning on the picker runtime error (WK-04)", errb.String())
	}
}

// TS-04-03 (WK-04): a RunPicker ERROR in the reconnect picker degrades through createSession to a
// pwd-create with a VISIBLE stderr warning (no `return 1`). Cwds() is seeded EMPTY so the create
// funnel short-circuits to d.Pwd without constructing a second picker.
func TestReconnectPickerRunnerErrorDegradesToPwdCreate(t *testing.T) {
	client := &fakeClient{
		listResp:  twoSessions(), // >=1 cwd session so the picker branch is taken
		cwds:      nil,           // empty -> createSession short-circuits to d.Pwd (no second picker)
		startResp: contracts.SessionOpResult{Name: "claude-9"},
	}
	var attached []string
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:    testPwd,
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			return nil, fmt.Errorf("tty exploded")
		},
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return true },
		AttachedNames: func() map[string]bool { return nil },
	}
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0 (the reconnect picker error degrades to a pwd-create)", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != testPwd {
		t.Fatalf("start cwds = %v, want [%q] (pwd-create through the create funnel)", client.startCwds, testPwd)
	}
	if len(attached) != 1 || attached[0] != "claude-9" {
		t.Fatalf("attached = %v, want [claude-9]", attached)
	}
	if !strings.Contains(errb.String(), "warning") {
		t.Errorf("stderr = %q, want a visible warning on the reconnect picker error (WK-04)", errb.String())
	}
}

// TS-03-08 (WK-05): --cwd forces the value and skips the picker; Cwds() is NOT consulted.
func TestCreateLaunchCwdForcesAndSkipsPicker(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	d := Deps{
		Pwd:    "/work/Other",
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			t.Fatal("RunPicker must NOT be called under --cwd")
			return nil, nil
		},
		Out:          &bytes.Buffer{},
		Err:          &bytes.Buffer{},
		Attach:       recordAttach(&attached, nil),
		IsTTY:        func() bool { return true },
		LaunchCwd:    "/work/picked",
		LaunchCwdSet: true,
	}
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "/work/picked" {
		t.Fatalf("start cwds = %v, want [/work/picked] (--cwd forced verbatim)", client.startCwds)
	}
	if client.cwdsCalls != 0 {
		t.Errorf("Cwds() consulted %d times under --cwd, want 0", client.cwdsCalls)
	}
}

// TS-03-09 (WK-05): --cwd "" (LaunchCwdSet, empty value) forces "" verbatim, picker skipped.
func TestCreateLaunchCwdEmptyForced(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	d := Deps{
		Pwd:          "/work/Other",
		Client:       client,
		RunPicker:    func(tea.Model) (tea.Model, error) { t.Fatal("picker must not run under --cwd"); return nil, nil },
		Out:          &bytes.Buffer{},
		Err:          &bytes.Buffer{},
		Attach:       recordAttach(&attached, nil),
		IsTTY:        func() bool { return true },
		LaunchCwd:    "",
		LaunchCwdSet: true,
	}
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "" {
		t.Fatalf("start cwds = %v, want [\"\"] (the worker re-roots it to env.cwd)", client.startCwds)
	}
	if client.cwdsCalls != 0 {
		t.Errorf("Cwds() consulted %d times under --cwd \"\", want 0", client.cwdsCalls)
	}
}

// TS-03-10 (WK-02) + CT-18: the launch-folder view fronts the session view's "Start new session"
// path too, and it does so inside the SAME program — RunPicker is called exactly ONCE for the whole
// interaction. That is finding (b) structurally: two frames cannot stack in the scrollback if only
// one program ever runs, whereas the pre-rework shape ran a SECOND tea.Program for the folder picker
// after the first had already quit, which is what appended the second frame below the session list.
func TestReconnectStartNewRunsOneProgramToTheFolderView(t *testing.T) {
	client := &fakeClient{
		listResp:  twoSessions(), // [b, a, Start new]; the synthetic Start-new row is last
		cwds:      []string{"KubeCoder/worker", "KubeCoder"},
		startResp: contracts.SessionOpResult{Name: "claude-9"},
	}
	var attached []string
	var out, errb bytes.Buffer
	programs := 0
	d := Deps{
		Pwd:    testPwd, // testPwd=/work/proj is not in cwds, so a current-folder row appears too
		Client: client,
		RunPicker: func(m tea.Model) (tea.Model, error) {
			programs++
			// ONE key script for both views: Down,Down,Enter lands on "Start new session" and routes
			// the program to the folder view in place; Down,Enter then picks KubeCoder there.
			return scriptedRunner("down", "down", "enter", "down", "enter")(m)
		},
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return true },
		AttachedNames: func() map[string]bool { return nil },
	}
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if programs != 1 {
		t.Errorf("RunPicker ran %d programs, want exactly 1 (one program routes between the views in place; a second program stacks its frame below the first)", programs)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "KubeCoder" {
		t.Fatalf("start cwds = %v, want [KubeCoder] (the folder view ran inside the same program)", client.startCwds)
	}
	if len(attached) != 1 || attached[0] != "claude-9" {
		t.Fatalf("attached = %v, want [claude-9]", attached)
	}
}

// CT-23: a warning raised INSIDE the program — here the candidate fetch failing on the "Start new
// session" path — reaches the Err seam only AFTER the program returned. A stderr write while an
// alt-screen program holds the terminal corrupts its frame, so the warning must travel out in the
// outcome. The runner samples stderr as it hands the model back: it must still be empty there, and
// carry the warning once the call has returned.
func TestInProgramFetchErrorWarningDeferredUntilAfterTheProgram(t *testing.T) {
	client := &fakeClient{
		listResp:  twoSessions(),
		cwdsErr:   fmt.Errorf("discovery hiccup"),
		startResp: contracts.SessionOpResult{Name: "claude-9"},
	}
	var attached []string
	var out, errb bytes.Buffer
	stderrDuringProgram := -1
	d := Deps{
		Pwd:    testPwd,
		Client: client,
		RunPicker: func(m tea.Model) (tea.Model, error) {
			final, err := scriptedRunner("down", "down", "enter")(m) // Start new -> fetch -> error
			stderrDuringProgram = errb.Len()
			return final, err
		},
		Out:           &out,
		Err:           &errb,
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return true },
		AttachedNames: func() map[string]bool { return nil },
	}
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0 (a fetch error never hard-fails a create)", code)
	}
	if stderrDuringProgram != 0 {
		t.Errorf("stderr held %d bytes while the program was still running, want 0 (the warning must be carried out in the outcome, not written into a live frame)", stderrDuringProgram)
	}
	if !strings.Contains(errb.String(), "discovery hiccup") || !strings.Contains(errb.String(), "warning") {
		t.Errorf("stderr = %q, want the deferred fetch warning once the program returned", errb.String())
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != testPwd {
		t.Fatalf("start cwds = %v, want [%q] (a fetch error still creates in the pwd)", client.startCwds, testPwd)
	}
}

// CT-24: every external effect happens only AFTER the program has quit and restored the terminal —
// the attach exec replaces the process image, so it must never run inside the alternate screen. The
// runner samples the Start and Attach seams as it hands the model back; both must still be untouched
// there and have run by the time the mode returns.
func TestEffectsRunOnlyAfterTheProgramReturned(t *testing.T) {
	t.Run("open an existing session", func(t *testing.T) {
		client := &fakeClient{listResp: twoSessions()} // [b, a, Start new]; Enter picks b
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
		if code := Reconnect(d); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if opensDuring != 0 || attachesDuring != 0 {
			t.Errorf("while the program was running: %d opens, %d attaches; want 0 and 0 (the attach exec must run on a restored tty)", opensDuring, attachesDuring)
		}
		if len(attached) != 1 || attached[0] != "b" {
			t.Errorf("attached = %v, want [b] once the program returned", attached)
		}
	})

	t.Run("create through the folder view", func(t *testing.T) {
		client := &fakeClient{
			cwds:      []string{"KubeCoder"},
			startResp: contracts.SessionOpResult{Name: "claude-2"},
		}
		var attached []string
		startsDuring, attachesDuring := -1, -1
		var out, errb bytes.Buffer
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
		if code := StartSession(d); code != 0 {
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

// TS-10-01: --attach with a subscriber present forces an in-place attach AND suppresses the emit
// (create posts suppressEmit=true; open-existing skips the signal entirely); no confirmation.
func TestAttachForcesInPlaceSuppressesEmit(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
		var attached []string
		d, out, _ := smartDeps(client, &attached, TransportAttach)
		if code := StartSession(d); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.startSuppress) != 1 || !client.startSuppress[0] {
			t.Errorf("startSuppress = %v, want [true] (--attach create must suppress the emit)", client.startSuppress)
		}
		if len(attached) != 1 || attached[0] != "claude-2" {
			t.Errorf("attached = %v, want [claude-2] (in-place attach)", attached)
		}
		if strings.Contains(out.String(), "Opening session") {
			t.Errorf("stdout = %q, want NO confirmation under --attach", out.String())
		}
	})
	t.Run("open-existing", func(t *testing.T) {
		at := time.Now()
		client := &fakeClient{
			listResp:        contracts.SessionListResponse{Sessions: []contracts.SessionView{runningView("claude", testPwd, at)}},
			openDeliverable: true,
		}
		var attached []string
		d, out, _ := smartDeps(client, &attached, TransportAttach)
		if code := SmartSession(d); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if len(client.openCalls) != 0 {
			t.Errorf("OpenExisting calls = %v, want none (--attach skips the signal entirely)", client.openCalls)
		}
		if len(attached) != 1 || attached[0] != "claude" {
			t.Errorf("attached = %v, want [claude] (in-place attach)", attached)
		}
		if strings.Contains(out.String(), "Opening session") {
			t.Errorf("stdout = %q, want NO confirmation under --attach", out.String())
		}
	})
}

// TS-10-02: --no-attach with a subscriber present (deliverable) emits, confirms, returns 0, never
// attaches.
func TestNoAttachDeliverableConfirmsNoFallback(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: true}
	var attached []string
	d, out, _ := smartDeps(client, &attached, TransportNoAttach)
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startSuppress) != 1 || client.startSuppress[0] {
		t.Errorf("startSuppress = %v, want [false] (--no-attach still emits)", client.startSuppress)
	}
	if !strings.Contains(out.String(), "Opening session \"claude-2\" in VS Code") {
		t.Errorf("stdout = %q, want the confirmation", out.String())
	}
	if len(attached) != 0 {
		t.Errorf("attached = %v, want none (--no-attach never attaches)", attached)
	}
}

// TS-10-03 (Q2): --no-attach with NO subscriber emits, does NOT attach, prints a DISTINCT honest
// line (NOT the "Opening…" line, NOT silent), returns 0.
func TestNoAttachNoSubscriberHonestLineNoFallback(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}, startDeliverable: false}
	var attached []string
	d, out, _ := smartDeps(client, &attached, TransportNoAttach)
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 0 {
		t.Errorf("attached = %v, want none (--no-attach never falls back to attach)", attached)
	}
	printed := out.String()
	if printed == "" {
		t.Fatal("stdout is empty; want a distinct honest line (Q2 — never silent)")
	}
	if strings.Contains(printed, "Opening session") {
		t.Errorf("stdout = %q, must NOT be the false `Opening…` line (Q2)", printed)
	}
	if !strings.Contains(printed, "no VS Code window is listening") || !strings.Contains(printed, "Re-run") {
		t.Errorf("stdout = %q, want the distinct honest line telling the operator to re-run", printed)
	}
}

// --- slice 097 R3 (#244): `--cwd` resolves a RELATIVE value against the CALLER's shell cwd ---
//
// The flag is caller-cwd-relative, but the worker's single normaliser joins a relative cwd onto
// /work (config.ResolveLaunchCwd, D091) — which is correct for the folder picker's /work-relative
// candidates and wrong for this flag. The CLI therefore makes a relative --cwd absolute against
// Deps.Pwd before it is sent, so the worker's rule (untouched) returns it verbatim.
//
// Coverage targets BARE `kc session` (SmartSession) — the entry point that survives the connect-verb
// collapse — and asserts the value that reaches Client.Start.

// cwdFlagDeps builds Deps for a bare-`kc session` create under `--cwd`: a pwd distinct from /work so
// a caller-relative resolution is visibly different from a /work-relative one, an empty session list
// (0 running in cwd -> the smart default creates), and a RunPicker that fails the test if the create
// funnel ever reaches the folder view.
func cwdFlagDeps(t *testing.T, client *fakeClient, pwd, cwd string, cwdSet bool) Deps {
	t.Helper()
	var attached []string
	return Deps{
		Pwd:           pwd,
		Client:        client,
		RunPicker:     noPicker(t, "--cwd skips the launch-folder view"),
		Out:           &bytes.Buffer{},
		Err:           &bytes.Buffer{},
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return true },
		AttachedNames: func() map[string]bool { return nil },
		LaunchCwd:     cwd,
		LaunchCwdSet:  cwdSet,
	}
}

// The full flag-form table, asserted on the cwd reaching Client.Start. The caller's pwd is
// /work/KubeCoderTestRepo — the card's own reproduction — so every relative row lands under it and
// NOT under /work.
func TestSmartSessionCwdFlagResolution(t *testing.T) {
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
			d := cwdFlagDeps(t, client, pwd, tc.flag, true)
			if code := SmartSession(d); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if len(client.startCwds) != 1 || client.startCwds[0] != tc.want {
				t.Fatalf("--cwd %q: start cwds = %v, want [%q] (%s)", tc.flag, client.startCwds, tc.want, tc.why)
			}
			if client.cwdsCalls != 0 {
				t.Errorf("Cwds() consulted %d times under --cwd, want 0 (the flag skips the picker)", client.cwdsCalls)
			}
		})
	}
}

// The regression the resolution is most likely to introduce: a naive "make every --cwd absolute"
// would rewrite the EMPTY string to the caller's pwd and silently break the documented `--cwd ""`
// contract (presence via Flags().Changed("cwd"), value "" -> the worker applies the env.cwd default).
// The empty string must stay empty.
func TestSmartSessionCwdFlagEmptyStaysEmptySoTheWorkerAppliesEnvCwd(t *testing.T) {
	client := &fakeClient{cwds: []string{"KubeCoder"}, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	d := cwdFlagDeps(t, client, "/work/KubeCoderTestRepo", "", true)
	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "" {
		t.Fatalf("start cwds = %v, want [\"\"] (--cwd \"\" keeps meaning `use the env.cwd default`, NOT the caller's pwd)", client.startCwds)
	}
}

// An ABSENT --cwd is no override at all: the create funnel runs unchanged (here: no candidates ->
// create in pwd), and nothing is resolved.
func TestSmartSessionCwdFlagAbsentIsNoOverride(t *testing.T) {
	const pwd = "/work/KubeCoderTestRepo"
	client := &fakeClient{cwds: nil, startResp: contracts.SessionOpResult{Name: "claude-2"}}
	d := cwdFlagDeps(t, client, pwd, "", false)
	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != pwd {
		t.Fatalf("start cwds = %v, want [%q] (no --cwd -> the funnel's own pwd fallback, unchanged)", client.startCwds, pwd)
	}
	if client.cwdsCalls != 1 {
		t.Errorf("Cwds() consulted %d times, want 1 (an absent --cwd still resolves via the funnel)", client.cwdsCalls)
	}
}

// The invariant that bounds the resolution: it applies to the FLAG value and nothing else. A launch
// cwd chosen in the folder picker is a /work-relative candidate string BY DESIGN (D087/D091) and must
// reach Start unresolved, so the worker re-roots it onto /work. Joining it onto the caller's pwd
// would send /work/KubeCoderTestRepo/KubeCoder.
//
// Slice 097 task 03 re-homes this assertion onto the --ui New tab when it deletes the create-path
// folder picker; it is written here because that is where the picker lives today.
func TestPickerChosenCandidateIsNotResolvedAgainstPwd(t *testing.T) {
	client := &fakeClient{
		cwds:      []string{"KubeCoder"},
		startResp: contracts.SessionOpResult{Name: "claude-2"},
	}
	var attached []string
	d := Deps{
		Pwd:           "/work/KubeCoderTestRepo",
		Client:        client,
		RunPicker:     scriptedRunner("enter"), // the single candidate row
		Out:           &bytes.Buffer{},
		Err:           &bytes.Buffer{},
		Attach:        recordAttach(&attached, nil),
		IsTTY:         func() bool { return true },
		AttachedNames: func() map[string]bool { return nil },
	}
	if code := SmartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "KubeCoder" {
		t.Fatalf("start cwds = %v, want [KubeCoder] (a picker candidate stays /work-relative; only --cwd is resolved)", client.startCwds)
	}
}

// The empty-pwd precondition still fires FIRST on bare `kc session`, including under a relative
// --cwd: an unknown pwd must stay a loud failure, never a silent "resolve against nothing" that
// would send the bare relative string and let the worker re-root it onto /work.
func TestSmartSessionEmptyPwdFailsLoudlyUnderRelativeCwdFlag(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-2"}}
	d := cwdFlagDeps(t, client, "", "sub", true)
	var errb bytes.Buffer
	d.Err = &errb
	if code := SmartSession(d); code != 1 {
		t.Fatalf("exit = %d, want 1 (an empty pwd is fatal before any resolution)", code)
	}
	if !strings.Contains(errb.String(), "cannot determine working directory") {
		t.Errorf("stderr = %q, want the empty-pwd message", errb.String())
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0 (never resolve --cwd against an unknown pwd)", client.startCalls)
	}
}

// The SAME resolved value must reach the create the session view's "Start new session" row performs
// (sessionApp.startNew, app.go), which is the second consumer of the flag: newSessionApp carries the
// resolved launch cwd, so an operator who reaches a create through the picker forces the identical
// directory as one who does not. Without this, `--cwd sub` would mean two different folders
// depending on which route the create took.
func TestSessionAppCarriesTheResolvedCwdFlag(t *testing.T) {
	const pwd = "/work/KubeCoderTestRepo"
	client := &fakeClient{}
	d := cwdFlagDeps(t, client, pwd, "sub", true)
	m := newSessionApp(d, twoSessions(), nil)
	if m.launchCwd != pwd+"/sub" {
		t.Fatalf("sessionApp.launchCwd = %q, want %q (the in-program create forces the same resolved folder)", m.launchCwd, pwd+"/sub")
	}
	if !m.launchCwdSet {
		t.Error("sessionApp.launchCwdSet = false, want true (presence is carried through unchanged)")
	}
}

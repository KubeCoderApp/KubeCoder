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

// fakeClient is a scripted localclient.Client: List/Start return canned values or errors and
// record whether Start was called.
type fakeClient struct {
	listResp   contracts.SessionListResponse
	listErr    error
	startResp  contracts.SessionOpResult
	startErr   error
	startCalls int
}

func (f *fakeClient) List() (contracts.SessionListResponse, error) {
	return f.listResp, f.listErr
}

func (f *fakeClient) Start() (contracts.SessionOpResult, error) {
	f.startCalls++
	return f.startResp, f.startErr
}

// recordAttach returns an Attach seam that records the requested name (and never execs).
func recordAttach(attached *[]string, err error) func(string) error {
	return func(name string) error {
		*attached = append(*attached, name)
		return err
	}
}

// scriptedRunner drives the model headlessly through Update with the scripted key strings (no
// real terminal): it feeds each key as a tea.KeyMsg, stopping as soon as the model produces the
// tea.Quit command (Enter/Esc). This is the test analogue of tea.NewProgram(m).Run().
func scriptedRunner(keys ...string) func(tea.Model) (tea.Model, error) {
	return func(m tea.Model) (tea.Model, error) {
		cur := m
		for _, k := range keys {
			next, cmd := cur.Update(keyMsg(k))
			cur = next
			if isQuit(cmd) {
				break
			}
		}
		return cur, nil
	}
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
	default:
		return tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(s)}
	}
}

// isQuit reports whether a tea.Cmd is the tea.Quit command (which returns a tea.QuitMsg).
func isQuit(cmd tea.Cmd) bool {
	if cmd == nil {
		return false
	}
	_, ok := cmd().(tea.QuitMsg)
	return ok
}

func twoSessions() contracts.SessionListResponse {
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	return contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "a", State: contracts.SessionStateRunning, Cwd: "proj", LastActivityAt: older},
		{Name: "b", State: contracts.SessionStateRunning, Cwd: "proj", LastActivityAt: newer},
	}}
}

// baseDeps builds Deps with the given client + a scripted picker runner, recording attaches and
// capturing stdout/stderr.
func baseDeps(client *fakeClient, attached *[]string, tty bool, keys ...string) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Client:    client,
		RunPicker: scriptedRunner(keys...),
		Out:       &out,
		Err:       &errb,
		Attach:    recordAttach(attached, nil),
		IsTTY:     func() bool { return tty },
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
	entries := buildEntries(client.listResp)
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
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			t.Fatal("RunPicker must NOT be called without a TTY")
			return nil, nil
		},
		Out:    &out,
		Err:    &errb,
		Attach: recordAttach(&attached, nil),
		IsTTY:  func() bool { return false },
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

package sessioncli

import (
	"bytes"
	"fmt"
	"strings"
	"testing"
	"time"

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

// scriptedKeys returns a ReadKey seam that emits the given keys in order, then errors (a guard
// so a test that never selects an entry fails loudly rather than blocking).
func scriptedKeys(keys ...Key) func() (Key, error) {
	i := 0
	return func() (Key, error) {
		if i >= len(keys) {
			return KeyOther, fmt.Errorf("scripted key stream exhausted")
		}
		k := keys[i]
		i++
		return k, nil
	}
}

// recordAttach returns an Attach seam that records the requested name (and never execs).
func recordAttach(attached *[]string, err error) func(string) error {
	return func(name string) error {
		*attached = append(*attached, name)
		return err
	}
}

func twoSessions() contracts.SessionListResponse {
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	return contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "a", State: contracts.SessionStateRunning, Cwd: "proj", LastActivityAt: older},
		{Name: "b", State: contracts.SessionStateRunning, Cwd: "proj", LastActivityAt: newer},
	}}
}

// baseDeps builds Deps with a TTY present and the given client + scripted keys, recording
// attaches and capturing stdout/stderr.
func baseDeps(client *fakeClient, attached *[]string, tty bool, keys ...Key) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Client:  client,
		ReadKey: scriptedKeys(keys...),
		Out:     &out,
		Err:     &errb,
		Attach:  recordAttach(attached, nil),
		IsTTY:   func() bool { return tty },
	}
	return d, &out, &errb
}

// TS-04-01: ordered [b,a,Start new session], first (b) pre-selected, Enter -> attach b.
func TestPickerFirstPreselectedEnterAttaches(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, KeyEnter)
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

// TS-04-02: Down then Enter -> attach a.
func TestPickerDownThenEnter(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, KeyDown, KeyEnter)
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "a" {
		t.Fatalf("attached = %v, want [a]", attached)
	}
}

// TS-04-03: Down to the last ("Start new session") then Enter -> Start then attach the returned name.
func TestPickerStartNewLast(t *testing.T) {
	client := &fakeClient{listResp: twoSessions(), startResp: contracts.SessionOpResult{Name: "claude-2"}}
	var attached []string
	// entries: [b, a, Start new session] => Down, Down lands on the last row.
	d, _, _ := baseDeps(client, &attached, true, KeyDown, KeyDown, KeyEnter)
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

// TS-04-04: no sessions -> ["Exit","Start new session"], Exit pre-selected, Enter -> no-op exit 0.
func TestPickerEmptyExitPreselected(t *testing.T) {
	client := &fakeClient{listResp: contracts.SessionListResponse{}}
	var attached []string
	d, out, _ := baseDeps(client, &attached, true, KeyEnter)
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none", attached)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0", client.startCalls)
	}
	// The first-rendered row (the pre-selected one) must be Exit.
	firstLine := strings.SplitN(out.String(), "\n", 2)[0]
	if !strings.Contains(firstLine, exitLabel) || !strings.HasPrefix(firstLine, "> ") {
		t.Fatalf("first row = %q, want the pre-selected %q", firstLine, exitLabel)
	}
}

// TS-04-05: Esc exits without attaching.
func TestPickerEsc(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, KeyEsc)
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 0 || client.startCalls != 0 {
		t.Fatalf("attached = %v, startCalls = %d, want none", attached, client.startCalls)
	}
}

// TS-04-06: no TTY -> print the list (name + hint) and exit non-zero, no attach.
func TestPickerNoTTYPrints(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, out, _ := baseDeps(client, &attached, false)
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

// TS-04-07: client.List error -> stderr + exit non-zero, no attach.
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

// TS-04-08: no-TTY empty list -> prints the (Exit/Start) rows, exit non-zero, no attach.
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

// --- TS-05: the direct "Start a new session" mode ---

// TS-05-01: Start -> attach the returned name.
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

// TS-05-02: Start error -> stderr + exit non-zero, no exec.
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

// TS-05-03: Start ok but exec error -> exit non-zero.
func TestStartSessionExecError(t *testing.T) {
	client := &fakeClient{startResp: contracts.SessionOpResult{Name: "claude-3"}}
	var out, errb bytes.Buffer
	d := Deps{
		Client:  client,
		Out:     &out,
		Err:     &errb,
		Attach:  func(string) error { return fmt.Errorf("exec failed") },
		IsTTY:   func() bool { return true },
		ReadKey: scriptedKeys(),
	}
	if code := StartSession(d); code == 0 {
		t.Fatalf("exit = %d, want non-zero", code)
	}
}

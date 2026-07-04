package sessioncli

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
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
	case "ctrl+a":
		return tea.KeyMsg{Type: tea.KeyCtrlA}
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

// noAttachedSessions is the default fake AttachedSessions seam: an empty set (no attached clients),
// nil error — the neutral no-op basis every test that does not exercise the WK-01 filter builds on.
// It is UNRELATED to recordAttach (the test-only attach RECORDER) — this fakes the tmux attached-
// session QUERY the picker filters against (plan-review Minor 1).
func noAttachedSessions() (map[string]bool, error) {
	return map[string]bool{}, nil
}

// baseDeps builds Deps with the given client + a scripted picker runner, recording attaches and
// capturing stdout/stderr, scoped to the same-dir twoSessions() pwd (testPwd) so both rows survive
// the filter.
func baseDeps(client *fakeClient, attached *[]string, tty bool, keys ...string) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:              testPwd,
		Client:           client,
		RunPicker:        scriptedRunner(keys...),
		Out:              &out,
		Err:              &errb,
		Attach:           recordAttach(attached, nil),
		IsTTY:            func() bool { return tty },
		AttachedSessions: noAttachedSessions,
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
	entries := buildEntries(client.listResp, testPwd)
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
		Out:              &out,
		Err:              &errb,
		Attach:           recordAttach(&attached, nil),
		IsTTY:            func() bool { return false },
		AttachedSessions: noAttachedSessions,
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

// --- slice 067: the reconnect picker's attached-session filter (WK-01/#98) ---

// TS-01-01: the default cwd-scoped view hides an attached session; Enter attaches the survivor.
func TestPickerHidesAttachedDefaultView(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "enter")
	d.AttachedSessions = func() (map[string]bool, error) {
		return map[string]bool{"b": true}, nil
	}
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "a" {
		t.Fatalf("attached = %v, want [a] (b is hidden, already attached elsewhere)", attached)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0", client.startCalls)
	}
}

// TS-01-02: the Ctrl+A all-folders rebuild ALSO hides an attached session — proving the filter
// reaches pickerModel.resp (the Ctrl+A rebuild's basis), not just the default view. Without the
// filter reaching there, in-b (sorted newest-first) would land at cursor 0 instead of in-a.
func TestPickerCtrlAHidesAttachedCrossFolder(t *testing.T) {
	client := &fakeClient{listResp: twoDirSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "ctrl+a", "enter")
	d.Pwd = "/work/a"
	d.AttachedSessions = func() (map[string]bool, error) {
		return map[string]bool{"in-b": true}, nil
	}
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(client.openCalls) != 1 || client.openCalls[0] != "in-a" {
		t.Fatalf("OpenExisting calls = %v, want [in-a] (in-b hidden even after Ctrl+A expands)", client.openCalls)
	}
}

// TS-01-03: the no-TTY print-list branch hides an attached session too.
func TestPickerNoTTYHidesAttached(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, out, _ := baseDeps(client, &attached, false)
	d.AttachedSessions = func() (map[string]bool, error) {
		return map[string]bool{"b": true}, nil
	}
	if code := Reconnect(d); code == 0 {
		t.Fatalf("exit = %d, want non-zero (no TTY)", code)
	}
	printed := out.String()
	if !strings.Contains(printed, "a\t") {
		t.Errorf("no-TTY output %q must still list a", printed)
	}
	if strings.Contains(printed, "b\t") {
		t.Errorf("no-TTY output %q must NOT list the attached session b", printed)
	}
}

// TS-01-04: an AttachedSessions query error fails OPEN — every session is shown, identical to the
// unfiltered baseline (TestPickerFirstPreselectedEnterAttaches).
func TestPickerAttachedQueryErrorFailsOpen(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "enter")
	d.AttachedSessions = func() (map[string]bool, error) {
		return nil, fmt.Errorf("tmux not found")
	}
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "b" {
		t.Fatalf("attached = %v, want [b] (fail-open: unfiltered, b pre-selected as most-recent)", attached)
	}
}

// TS-01-05: filtering out every session falls through to the existing no-candidates [Exit, Start
// new session] pair (Exit pre-selected) — never a dead end.
func TestPickerAllAttachedFallsThroughToExitStartNew(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	d, _, _ := baseDeps(client, &attached, true, "enter")
	d.AttachedSessions = func() (map[string]bool, error) {
		return map[string]bool{"a": true, "b": true}, nil
	}
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none (Exit pre-selected, Enter closes doing nothing)", attached)
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0", client.startCalls)
	}
}

// TS-01-06: filterAttached removes only the named sessions and preserves order.
func TestFilterAttachedRemovesOnlyNamedKeepsOrder(t *testing.T) {
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "a", Cwd: testPwd},
		{Name: "b", Cwd: testPwd},
		{Name: "c", Cwd: testPwd},
	}}
	d := Deps{AttachedSessions: func() (map[string]bool, error) {
		return map[string]bool{"b": true}, nil
	}}
	got := filterAttached(d, resp)
	if len(got.Sessions) != 2 || got.Sessions[0].Name != "a" || got.Sessions[1].Name != "c" {
		t.Fatalf("filterAttached = %+v, want [a, c] (b removed, order preserved)", got.Sessions)
	}
}

// TS-01-07: a filterAttached error leaves resp unchanged (fail open, in isolation from Reconnect).
func TestFilterAttachedErrorReturnsUnchanged(t *testing.T) {
	resp := twoSessions()
	d := Deps{AttachedSessions: func() (map[string]bool, error) {
		return nil, fmt.Errorf("boom")
	}}
	got := filterAttached(d, resp)
	if len(got.Sessions) != len(resp.Sessions) {
		t.Fatalf("filterAttached = %+v, want unchanged %+v", got.Sessions, resp.Sessions)
	}
	for i := range resp.Sessions {
		if got.Sessions[i].Name != resp.Sessions[i].Name {
			t.Fatalf("filterAttached reordered/changed sessions: got %+v, want %+v", got.Sessions, resp.Sessions)
		}
	}
}

// TS-01-08: parseAttachedSessions treats every non-blank line as an attached session name — the
// shape real tmux 3.5a actually emits for `list-clients -F "#{client_session}"` (one bare name per
// attached client, no separator). This is the hotfix's regression coverage for the original defect:
// real tmux does NOT preserve a literal tab in `-F` output (it renders as `_`), so a bare-name line
// like "claude" with no tab must still be parsed as attached rather than skipped.
func TestParseAttachedSessionsBareNameLines(t *testing.T) {
	// Two clients attached to "claude" (duplicate lines coalesce into one set entry), one client
	// attached to "foo", and a trailing blank line from the final newline (must be skipped).
	out := "claude\nclaude\nfoo\n"
	got := parseAttachedSessions(out)
	want := map[string]bool{"claude": true, "foo": true}
	if len(got) != len(want) {
		t.Fatalf("parseAttachedSessions(%q) = %v, want %v", out, got, want)
	}
	for name, v := range want {
		if got[name] != v {
			t.Errorf("parseAttachedSessions(%q)[%q] = %v, want %v", out, name, got[name], v)
		}
	}
}

// TS-01-08b: no attached clients at all (real tmux emits empty output, not a zero-count line) must
// parse to an empty map, not a map containing an empty-string key.
func TestParseAttachedSessionsEmptyOutput(t *testing.T) {
	got := parseAttachedSessions("")
	if len(got) != 0 {
		t.Fatalf("parseAttachedSessions(\"\") = %v, want empty map", got)
	}
}

// TS-01-08c: a single client on a single session — the minimal real-tmux shape (one bare name, no
// trailing content). This is the exact case the original tab-based parser silently dropped in
// production (real tmux renders the tab as "_", so strings.Cut found no tab and skipped the line).
func TestParseAttachedSessionsSingleBareName(t *testing.T) {
	got := parseAttachedSessions("claude\n")
	if len(got) != 1 || !got["claude"] {
		t.Fatalf("parseAttachedSessions(\"claude\\n\") = %v, want {claude: true}", got)
	}
}

// TS-01-09: attachedListArgv returns the exact pure argv (no exec performed) — the hotfixed
// `list-clients -F "#{client_session}"` form, chosen because it has no separator or count field for
// a tmux rendering quirk to defeat.
func TestAttachedListArgvExact(t *testing.T) {
	got := attachedListArgv()
	want := []string{"tmux", "list-clients", "-F", "#{client_session}"}
	if len(got) != len(want) {
		t.Fatalf("attachedListArgv() = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("attachedListArgv() = %v, want %v", got, want)
		}
	}
}

// --- slice 067: isTTY real-terminal detection (WK-03/#103) ---

// TS-02-01: /dev/null is a character device but NOT a terminal — isTTY() must report false (the
// pre-fix os.ModeCharDevice check would have reported true).
func TestIsTTYDevNullIsNotATerminal(t *testing.T) {
	f, err := os.Open(os.DevNull)
	if err != nil {
		t.Fatalf("open /dev/null: %v", err)
	}
	defer f.Close()

	orig := os.Stdin
	os.Stdin = f
	defer func() { os.Stdin = orig }()

	if isTTY() {
		t.Error("isTTY() = true for /dev/null, want false (a character device, but not a terminal)")
	}
}

// TS-02-02: a regular file redirect is not a terminal — the same classification as before the fix
// (a regression guard proving pipes/regular-file redirects are unaffected).
func TestIsTTYRegularFileIsNotATerminal(t *testing.T) {
	path := filepath.Join(t.TempDir(), "stdin.txt")
	if err := os.WriteFile(path, []byte("hello\n"), 0o644); err != nil {
		t.Fatalf("write temp file: %v", err)
	}
	f, err := os.Open(path)
	if err != nil {
		t.Fatalf("open temp file: %v", err)
	}
	defer f.Close()

	orig := os.Stdin
	os.Stdin = f
	defer func() { os.Stdin = orig }()

	if isTTY() {
		t.Error("isTTY() = true for a regular file, want false (regression guard)")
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
	entries := buildEntries(twoDirSessions(), "/work/a")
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
	entries := buildEntries(resp, "/work")
	if len(entries) != 2 || entries[0].label != "at-work" {
		t.Fatalf("entries = %+v, want the /work session offered (RE-02)", entries)
	}
}

// TS-07-03 (RE-06): a /home/me cwd matches verbatim (a cwd outside /work is offered).
func TestPickerMatchesNonWorkCwd(t *testing.T) {
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "at-home", State: contracts.SessionStateRunning, Cwd: "/home/me", LastActivityAt: time.Now()},
	}}
	entries := buildEntries(resp, "/home/me")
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
		Out:              &out,
		Err:              &errb,
		Attach:           recordAttach(&attached, nil),
		IsTTY:            func() bool { return false },
		AttachedSessions: noAttachedSessions,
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
		Pwd:              testPwd,
		Client:           client,
		Transport:        transport,
		RunPicker:        scriptedRunner(keys...),
		Out:              &out,
		Err:              &errb,
		Attach:           recordAttach(attached, nil),
		IsTTY:            func() bool { return true },
		AttachedSessions: noAttachedSessions,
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

// folderKeys drives ONLY a folderModel headlessly with the scripted keys, returning any other model
// (the reconnect pickerModel) unchanged — so a Deps shared across the reconnect picker AND the folder
// picker can script the folder picker without the reconnect picker consuming its keys (reviewer
// Minor A). For the folder model it stops as soon as a tea.Quit is produced (Enter/Esc).
func folderKeys(keys ...string) func(tea.Model) (tea.Model, error) {
	return func(m tea.Model) (tea.Model, error) {
		if _, ok := m.(folderModel); !ok {
			return m, nil
		}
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

// folderDeps builds Deps for the folder-picker funnel tests: a TTY, the scripted folder runner, and
// the given pwd (which decides pre-highlight vs the current-folder row).
func folderDeps(client *fakeClient, attached *[]string, pwd string, keys ...string) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:       pwd,
		Client:    client,
		RunPicker: folderKeys(keys...),
		Out:       &out,
		Err:       &errb,
		Attach:    recordAttach(attached, nil),
		IsTTY:     func() bool { return true },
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

// TS-03-01 (WK-04 inversion, #103): a RunPicker construction/runtime error on the create/folder
// picker DEGRADES TO A PWD-CREATE — Start IS called, with the pwd, exit 0, a visible stderr warning
// distinct from the reconnect picker's own "picker error:" line (that text now belongs solely to
// reconnectPicker's separate call site — TestReconnectPickerRunnerErrorStillExitsOne below). This is
// the inverted form of the old TestCreateFolderPickerRunnerErrorTreatedAsCancel (which asserted the
// pre-WK-04 cancel behavior); REQ-11/REQ-13 lock the two paths as deliberately different outcomes.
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
		Out:    &out,
		Err:    &errb,
		Attach: recordAttach(&attached, nil),
		IsTTY:  func() bool { return true },
	}
	if code := StartSession(d); code != 0 {
		t.Fatalf("exit = %d, want 0 (picker-error fallback creates in the pwd)", code)
	}
	if len(client.startCwds) != 1 || client.startCwds[0] != "/work/Other" {
		t.Fatalf("start cwds = %v, want [/work/Other] (a picker runtime error degrades to a pwd-create)", client.startCwds)
	}
	if strings.Contains(errb.String(), "picker error:") {
		t.Errorf("stderr = %q, must NOT carry the reconnect picker's distinct 'picker error:' text", errb.String())
	}
	if !strings.Contains(errb.String(), "warning") || !strings.Contains(errb.String(), "tty exploded") {
		t.Errorf("stderr = %q, want a visible warning naming the runner error", errb.String())
	}
}

// TS-03-03 (WK-04 regression guard, REQ-13): the RECONNECT picker's OWN RunPicker error is UNCHANGED
// by WK-04 — it still prints "picker error:" and exits 1, with zero Start calls and zero attaches,
// proving the create-path pwd-create fallback above did not leak into reconnectPicker's separate
// call site.
func TestReconnectPickerRunnerErrorStillExitsOne(t *testing.T) {
	client := &fakeClient{listResp: twoSessions()}
	var attached []string
	var out, errb bytes.Buffer
	d := Deps{
		Pwd:    testPwd,
		Client: client,
		RunPicker: func(tea.Model) (tea.Model, error) {
			return nil, fmt.Errorf("tty exploded")
		},
		Out:              &out,
		Err:              &errb,
		Attach:           recordAttach(&attached, nil),
		IsTTY:            func() bool { return true },
		AttachedSessions: noAttachedSessions,
	}
	if code := Reconnect(d); code != 1 {
		t.Fatalf("exit = %d, want 1 (the reconnect picker's own runner error is unchanged)", code)
	}
	if !strings.Contains(errb.String(), "picker error:") {
		t.Errorf("stderr = %q, want the unchanged 'picker error:' line", errb.String())
	}
	if client.startCalls != 0 {
		t.Errorf("Start called %d times, want 0", client.startCalls)
	}
	if len(attached) != 0 {
		t.Errorf("attached = %v, want none", attached)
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

// TS-03-10 (WK-02, reviewer Minor A): the folder picker fronts the reconnect picker's "Start new
// session" path too (activate -> createSession). With a TTY + non-empty cwds, choosing "Start new"
// then a candidate in the folder picker starts in that candidate. The model-branching runner drives
// the reconnect picker to "Start new" and the folder picker to the candidate independently.
func TestReconnectStartNewRunsFolderPicker(t *testing.T) {
	client := &fakeClient{
		listResp:  twoSessions(), // [b, a, Start new]; the synthetic Start-new row is last
		cwds:      []string{"KubeCoder/worker", "KubeCoder"},
		startResp: contracts.SessionOpResult{Name: "claude-9"},
	}
	var attached []string
	var out, errb bytes.Buffer
	// A runner that branches on model type: the reconnect pickerModel gets Down,Down,Enter (lands on
	// "Start new"); the folderModel gets Down,Enter (picks the second candidate, KubeCoder).
	runner := func(m tea.Model) (tea.Model, error) {
		switch m.(type) {
		case pickerModel:
			return scriptedRunner("down", "down", "enter")(m)
		case folderModel:
			return scriptedRunner("down", "enter")(m)
		default:
			t.Fatalf("unexpected model type %T", m)
			return nil, nil
		}
	}
	d := Deps{
		Pwd:              testPwd, // a candidate? no — testPwd=/work/proj is not in cwds, so a current-folder row appears too
		Client:           client,
		RunPicker:        runner,
		Out:              &out,
		Err:              &errb,
		Attach:           recordAttach(&attached, nil),
		IsTTY:            func() bool { return true },
		AttachedSessions: noAttachedSessions,
	}
	if code := Reconnect(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	// The reconnect picker chose "Start new" -> createSession -> the folder picker chose KubeCoder.
	if len(client.startCwds) != 1 || client.startCwds[0] != "KubeCoder" {
		t.Fatalf("start cwds = %v, want [KubeCoder] (the folder picker ran on the Start-new path)", client.startCwds)
	}
	if len(attached) != 1 || attached[0] != "claude-9" {
		t.Fatalf("attached = %v, want [claude-9]", attached)
	}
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

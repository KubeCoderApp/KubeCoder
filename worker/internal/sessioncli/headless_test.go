package sessioncli

import (
	"bytes"
	"context"
	"errors"
	"os"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
)

// streamScript scripts one fake response-SSE connection: an open error, OR a sequence of events
// followed by either a clean close (a drop, when blockUntilCancel is false) or a block-until-cancel
// (the kill case — never a terminal result).
type streamScript struct {
	openErr          error
	events           []localclient.ResponseEvent
	blockUntilCancel bool
}

// fakeDriveClient is a scripted localclient.DriveClient: each method returns a canned value/error and
// records its calls, and StreamResponse pops one streamScript per call (recording the offset) so the
// reconnect and kill paths are driven deterministically without a real network. A bounded call — the
// pre-send probe — plays probe instead, and a zero probe is a fresh session's: one `incomplete`.
type fakeDriveClient struct {
	createSnap  contracts.StatusSnapshot
	createErr   error
	createReq   contracts.HeadlessCreateRequest
	createCalls int

	sendErr   error
	sendMsgs  []string
	sendNames []string
	onSend    func()

	interruptErr   error
	interruptCalls []string

	statusSnap  contracts.StatusSnapshot
	statusErr   error
	statusCalls []string

	endErr   error
	endCalls []string

	streams       []streamScript
	streamIdx     int
	streamOffsets []int

	probe        streamScript
	probeOffsets []int
	probeWaitMs  []int
}

func (f *fakeDriveClient) CreateHeadless(req contracts.HeadlessCreateRequest) (contracts.StatusSnapshot, error) {
	f.createCalls++
	f.createReq = req
	return f.createSnap, f.createErr
}

func (f *fakeDriveClient) SendHeadless(name, message string) error {
	f.sendNames = append(f.sendNames, name)
	f.sendMsgs = append(f.sendMsgs, message)
	if f.onSend != nil {
		f.onSend()
	}
	return f.sendErr
}

func (f *fakeDriveClient) InterruptHeadless(name string) error {
	f.interruptCalls = append(f.interruptCalls, name)
	return f.interruptErr
}

func (f *fakeDriveClient) StatusSession(name string) (contracts.StatusSnapshot, error) {
	f.statusCalls = append(f.statusCalls, name)
	return f.statusSnap, f.statusErr
}

func (f *fakeDriveClient) EndSession(name string) error {
	f.endCalls = append(f.endCalls, name)
	return f.endErr
}

func (f *fakeDriveClient) StreamResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan localclient.ResponseEvent, error) {
	if waitMs != nil {
		f.probeOffsets = append(f.probeOffsets, offset)
		f.probeWaitMs = append(f.probeWaitMs, *waitMs)
		sc := f.probe
		if sc.openErr == nil && sc.events == nil && !sc.blockUntilCancel {
			sc.events = []localclient.ResponseEvent{incompleteEvent()}
		}
		return play(ctx, sc)
	}
	f.streamOffsets = append(f.streamOffsets, offset)
	var sc streamScript
	if f.streamIdx < len(f.streams) {
		sc = f.streams[f.streamIdx]
	}
	f.streamIdx++
	return play(ctx, sc)
}

// play opens one scripted connection: its open error, or a channel carrying its events.
func play(ctx context.Context, sc streamScript) (<-chan localclient.ResponseEvent, error) {
	if sc.openErr != nil {
		return nil, sc.openErr
	}
	ch := make(chan localclient.ResponseEvent)
	go func() {
		defer close(ch)
		for _, ev := range sc.events {
			select {
			case ch <- ev:
			case <-ctx.Done():
				return
			}
		}
		if sc.blockUntilCancel {
			<-ctx.Done()
		}
	}()
	return ch, nil
}

// headlessSnap / interactiveSnap build the two status-snapshot kinds the tests key on. Each
// carries its name as its title (the wire field is required and never empty).
func headlessSnap(status contracts.HeadlessStatus) contracts.StatusSnapshot {
	s := status
	return contracts.StatusSnapshot{Name: "claude", Mode: contracts.SessionModeHeadless, Cwd: "/work/proj", Status: &s, Title: "claude"}
}

func interactiveSnap(attached bool) contracts.StatusSnapshot {
	a := attached
	return contracts.StatusSnapshot{Name: "claude", Mode: contracts.SessionModeInteractive, Cwd: "/work/proj", Attached: &a, Title: "claude"}
}

// driveDepsFor builds test DriveDeps over the fake, with stdin/prompt seams the tests override.
func driveDepsFor(f *fakeDriveClient) (DriveDeps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	d := DriveDeps{
		Client:     f,
		Out:        &out,
		Err:        &errb,
		In:         strings.NewReader(""),
		ReadFile:   func(string) ([]byte, error) { return nil, errors.New("no such file") },
		WriteFile:  func(string, []byte, os.FileMode) error { return nil },
		StdinIsTTY: func() bool { return false },
		Now:        func() time.Time { return time.Date(2026, 7, 11, 12, 0, 0, 0, time.UTC) },
		Sleep:      func(time.Duration) {},
	}
	return d, &out, &errb
}

func logEvent(line string, offset int) localclient.ResponseEvent {
	return localclient.ResponseEvent{Kind: localclient.ResponseEventLog, Log: contracts.LogEvent{Line: line, Offset: offset}}
}

func messageEvent(text string, offset int) localclient.ResponseEvent {
	return localclient.ResponseEvent{Kind: localclient.ResponseEventMessage, Message: contracts.MessageEvent{Text: text, Turn: 1, Offset: offset}}
}

func resultEvent(text string, isErr, interrupted bool) localclient.ResponseEvent {
	re := contracts.ResultEvent{Turn: 1, Result: &text}
	if isErr {
		re.IsError = &isErr
	}
	if interrupted {
		re.Interrupted = &interrupted
	}
	return localclient.ResponseEvent{Kind: localclient.ResponseEventResult, Result: re}
}

func incompleteEvent() localclient.ResponseEvent {
	return localclient.ResponseEvent{Kind: localclient.ResponseEventIncomplete, Status: contracts.HeadlessStatusIdle}
}

// --- create-headless ---

func TestCreateHeadlessPrintsName(t *testing.T) {
	f := &fakeDriveClient{createSnap: contracts.StatusSnapshot{Name: "claude-4"}}
	d, out, _ := driveDepsFor(f)
	agent := "reviewer"
	if code := CreateHeadless(d, contracts.HeadlessCreateRequest{Agent: &agent, Env: []string{"FOO=bar", "BAZ=qux"}}); code != 0 {
		t.Fatalf("CreateHeadless code = %d, want 0", code)
	}
	if strings.TrimSpace(out.String()) != "claude-4" {
		t.Fatalf("stdout = %q, want the assigned name claude-4", out.String())
	}
	if f.createReq.Agent == nil || *f.createReq.Agent != "reviewer" {
		t.Errorf("create req agent = %v, want the threaded reviewer", f.createReq.Agent)
	}
	// The env pass-through list forwards verbatim to the client (rides the create request onto the wire).
	if want := []string{"FOO=bar", "BAZ=qux"}; len(f.createReq.Env) != len(want) ||
		f.createReq.Env[0] != want[0] || f.createReq.Env[1] != want[1] {
		t.Errorf("create req env = %v, want %v forwarded", f.createReq.Env, want)
	}
}

func TestCreateHeadlessError(t *testing.T) {
	f := &fakeDriveClient{createErr: errors.New("daemon down")}
	d, out, errb := driveDepsFor(f)
	if code := CreateHeadless(d, contracts.HeadlessCreateRequest{}); code != 1 {
		t.Fatalf("code = %d, want 1 on a create failure", code)
	}
	if out.Len() != 0 {
		t.Errorf("stdout = %q, want empty on failure", out.String())
	}
	if !strings.Contains(errb.String(), "failed to create headless session") {
		t.Errorf("stderr = %q, want a create-failure line", errb.String())
	}
}

// A refused create prints the worker's cause, not a generic failure.
func TestCreateHeadlessPrintsTheWorkersCause(t *testing.T) {
	cause := `invalid sandbox scope: sandboxWritableDirs entry "out" is not an absolute path`
	f := &fakeDriveClient{createErr: &localclient.RefusalError{Problem: contracts.Problem{Title: cause, Status: 400}}}
	d, out, errb := driveDepsFor(f)
	if code := CreateHeadless(d, contracts.HeadlessCreateRequest{SandboxWritableDirs: []string{"out"}}); code != 1 {
		t.Fatalf("code = %d, want 1", code)
	}
	if out.Len() != 0 {
		t.Errorf("stdout = %q, want empty on a refusal", out.String())
	}
	if want := "failed to create headless session: " + cause + "\n"; errb.String() != want {
		t.Errorf("stderr = %q, want %q", errb.String(), want)
	}
}

// --- send ---

func TestSendPromptFileToStdout(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
		streams:    []streamScript{{events: []localclient.ResponseEvent{logEvent("thinking", 10), resultEvent("the answer", false, false)}}},
	}
	d, out, errb := driveDepsFor(f)
	d.ReadFile = func(p string) ([]byte, error) {
		if p != "/tmp/prompt.txt" {
			t.Errorf("ReadFile(%q), want /tmp/prompt.txt", p)
		}
		return []byte("do the thing"), nil
	}
	if code := Send(d, "claude", "/tmp/prompt.txt", "", false); code != 0 {
		t.Fatalf("Send code = %d, want 0", code)
	}
	if strings.TrimSpace(out.String()) != "the answer" {
		t.Errorf("stdout = %q, want the result text", out.String())
	}
	if strings.Contains(errb.String(), "thinking") {
		t.Errorf("stderr = %q, want NO log lines without -v", errb.String())
	}
	if len(f.sendMsgs) != 1 || f.sendMsgs[0] != "do the thing" {
		t.Errorf("sent messages = %v, want one prompt from the file", f.sendMsgs)
	}
}

func TestSendVerboseLogsToStderr(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
		streams:    []streamScript{{events: []localclient.ResponseEvent{logEvent("step one", 10), resultEvent("done", false, false)}}},
	}
	d, out, errb := driveDepsFor(f)
	d.ReadFile = func(string) ([]byte, error) { return []byte("go"), nil }
	if code := Send(d, "claude", "/tmp/p", "", true); code != 0 {
		t.Fatalf("Send code = %d, want 0", code)
	}
	if !strings.Contains(errb.String(), "step one") {
		t.Errorf("stderr = %q, want the condensed log line under -v", errb.String())
	}
	if strings.TrimSpace(out.String()) != "done" {
		t.Errorf("stdout = %q, want only the result on stdout", out.String())
	}
}

func TestSendPromptFromStdin(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
		streams:    []streamScript{{events: []localclient.ResponseEvent{resultEvent("ok", false, false)}}},
	}
	d, _, _ := driveDepsFor(f)
	d.In = strings.NewReader("piped prompt")
	if code := Send(d, "claude", "", "", false); code != 0 {
		t.Fatalf("Send code = %d, want 0", code)
	}
	if len(f.sendMsgs) != 1 || f.sendMsgs[0] != "piped prompt" {
		t.Errorf("sent = %v, want the stdin prompt", f.sendMsgs)
	}
}

func TestSendNoPromptOnTTY(t *testing.T) {
	f := &fakeDriveClient{statusSnap: headlessSnap(contracts.HeadlessStatusIdle)}
	d, _, errb := driveDepsFor(f)
	d.StdinIsTTY = func() bool { return true }
	if code := Send(d, "claude", "", "", false); code != 1 {
		t.Fatalf("Send code = %d, want 1 (no prompt on a TTY)", code)
	}
	if len(f.sendNames) != 0 {
		t.Errorf("send happened (%v) despite no prompt; want none", f.sendNames)
	}
	if !strings.Contains(errb.String(), "no prompt provided") {
		t.Errorf("stderr = %q, want the no-prompt line", errb.String())
	}
}

func TestSendBusy(t *testing.T) {
	f := &fakeDriveClient{statusSnap: headlessSnap(contracts.HeadlessStatusIdle), sendErr: localclient.ErrBusy}
	d, _, errb := driveDepsFor(f)
	d.In = strings.NewReader("go")
	if code := Send(d, "claude", "", "", false); code != 3 {
		t.Fatalf("Send code = %d, want 3 on a 409 session-busy", code)
	}
	if f.streamIdx != 0 {
		t.Errorf("opened the response stream %d times on a busy send, want 0", f.streamIdx)
	}
	if !strings.Contains(errb.String(), "busy") {
		t.Errorf("stderr = %q, want an honest busy line", errb.String())
	}
}

func TestSendInteractiveRefused(t *testing.T) {
	f := &fakeDriveClient{statusSnap: interactiveSnap(true)}
	d, _, errb := driveDepsFor(f)
	d.In = strings.NewReader("go")
	if code := Send(d, "claude", "", "", false); code != 4 {
		t.Fatalf("Send code = %d, want 4 (headless-only)", code)
	}
	if len(f.sendNames) != 0 {
		t.Errorf("send acted on an interactive session (%v); want it to never send", f.sendNames)
	}
	if !strings.Contains(errb.String(), "headless-only") {
		t.Errorf("stderr = %q, want the headless-only line", errb.String())
	}
}

func TestSendUnknownRefused(t *testing.T) {
	f := &fakeDriveClient{statusErr: localclient.ErrNotFound}
	d, _, errb := driveDepsFor(f)
	d.In = strings.NewReader("go")
	if code := Send(d, "ghost", "", "", false); code != 4 {
		t.Fatalf("Send code = %d, want 4 (no such session)", code)
	}
	if len(f.sendNames) != 0 {
		t.Errorf("send acted on an unknown name; want none")
	}
	if !strings.Contains(errb.String(), "no session named") {
		t.Errorf("stderr = %q, want the no-such-session line", errb.String())
	}
}

func TestSendResponseFile(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
		streams:    []streamScript{{events: []localclient.ResponseEvent{resultEvent("written answer", false, false)}}},
	}
	d, out, _ := driveDepsFor(f)
	d.In = strings.NewReader("go")
	var wrotePath string
	var wroteBytes []byte
	d.WriteFile = func(p string, b []byte, _ os.FileMode) error { wrotePath, wroteBytes = p, b; return nil }
	if code := Send(d, "claude", "", "/tmp/resp.txt", false); code != 0 {
		t.Fatalf("Send code = %d, want 0", code)
	}
	if wrotePath != "/tmp/resp.txt" || string(wroteBytes) != "written answer" {
		t.Errorf("wrote (%q,%q), want the result to /tmp/resp.txt", wrotePath, string(wroteBytes))
	}
	if out.Len() != 0 {
		t.Errorf("stdout = %q, want empty when --response-file is set", out.String())
	}
}

func TestSendReconnectsFromLastOffset(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
		streams: []streamScript{
			{events: []localclient.ResponseEvent{logEvent("partial", 42)}}, // drops after one log
			{events: []localclient.ResponseEvent{resultEvent("recovered", false, false)}},
		},
	}
	d, out, _ := driveDepsFor(f)
	d.In = strings.NewReader("go")
	if code := Send(d, "claude", "", "", false); code != 0 {
		t.Fatalf("Send code = %d, want 0 after a reconnect", code)
	}
	if len(f.streamOffsets) != 2 {
		t.Fatalf("opened the stream %d times, want 2 (initial + reconnect)", len(f.streamOffsets))
	}
	if f.streamOffsets[0] != 0 || f.streamOffsets[1] != 42 {
		t.Errorf("stream offsets = %v, want [0 42] (reconnect resumes at the last log offset)", f.streamOffsets)
	}
	if strings.TrimSpace(out.String()) != "recovered" {
		t.Errorf("stdout = %q, want the post-reconnect result", out.String())
	}
}

// A stream that drops just after a message frame reconnects at that frame's offset, so the frame is
// neither lost nor carried twice; the message itself prints nothing, -v or not.
func TestSendReconnectsPastAMessageFrame(t *testing.T) {
	for _, verbose := range []bool{false, true} {
		f := &fakeDriveClient{
			statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
			streams: []streamScript{
				{events: []localclient.ResponseEvent{logEvent("[text] Let me look.", 20), messageEvent("Let me look at the whole thing.", 70)}},
				{events: []localclient.ResponseEvent{logEvent("[result] Done", 90), resultEvent("fixed", false, false)}},
			},
		}
		d, out, errb := driveDepsFor(f)
		d.In = strings.NewReader("go")
		if code := Send(d, "claude", "", "", verbose); code != 0 {
			t.Fatalf("verbose=%v: Send code = %d, want 0 after a reconnect", verbose, code)
		}
		if len(f.streamOffsets) != 2 || f.streamOffsets[1] != 70 {
			t.Errorf("verbose=%v: stream offsets = %v, want [0 70] (resume past the message frame)", verbose, f.streamOffsets)
		}
		if out.String() != "fixed\n" {
			t.Errorf("verbose=%v: stdout = %q, want the result alone", verbose, out.String())
		}
		wantErr := ""
		if verbose {
			wantErr = "[text] Let me look.\n[result] Done\n"
		}
		if errb.String() != wantErr {
			t.Errorf("verbose=%v: stderr = %q, want %q (the log lines, no message)", verbose, errb.String(), wantErr)
		}
	}
}

// A send to a session with an earlier turn reads the stream at the end of that turn's log, found by a
// bounded probe before the message goes out, so -v prints this turn's log lines alone.
func TestSendVerboseSkipsEarlierTurns(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
		probe: streamScript{events: []localclient.ResponseEvent{
			logEvent("[text] turn one", 30), messageEvent("turn one, whole", 45), resultEvent("one", false, false),
		}},
		streams: []streamScript{{events: []localclient.ResponseEvent{logEvent("[text] turn two", 80), resultEvent("two", false, false)}}},
	}
	probedBeforeSend := false
	f.onSend = func() { probedBeforeSend = len(f.probeOffsets) == 1 }
	d, out, errb := driveDepsFor(f)
	d.In = strings.NewReader("go")
	if code := Send(d, "claude", "", "", true); code != 0 {
		t.Fatalf("Send code = %d, want 0", code)
	}
	if !probedBeforeSend {
		t.Error("the message was sent before the probe read the log")
	}
	if len(f.probeOffsets) != 1 || f.probeOffsets[0] != 0 || f.probeWaitMs[0] != 0 {
		t.Errorf("probe offsets = %v, waitMs = %v, want one probe at offset 0 with waitMs 0", f.probeOffsets, f.probeWaitMs)
	}
	if len(f.streamOffsets) != 1 || f.streamOffsets[0] != 45 {
		t.Errorf("stream offsets = %v, want [45] (the end of the earlier turn's log)", f.streamOffsets)
	}
	if errb.String() != "[text] turn two\n" {
		t.Errorf("stderr = %q, want this turn's log line alone", errb.String())
	}
	if out.String() != "two\n" {
		t.Errorf("stdout = %q, want this turn's result", out.String())
	}
}

// A session with no turn yet probes to `incomplete` with no frame, so its stream starts at 0.
func TestSendFirstTurnStartsAtZero(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
		streams:    []streamScript{{events: []localclient.ResponseEvent{resultEvent("ok", false, false)}}},
	}
	d, _, _ := driveDepsFor(f)
	d.In = strings.NewReader("go")
	if code := Send(d, "claude", "", "", false); code != 0 {
		t.Fatalf("Send code = %d, want 0", code)
	}
	if len(f.streamOffsets) != 1 || f.streamOffsets[0] != 0 {
		t.Errorf("stream offsets = %v, want [0]", f.streamOffsets)
	}
}

// A probe that fails exits nonzero before anything is sent, rather than reading from offset 0.
func TestSendProbeFailureNeverSends(t *testing.T) {
	for _, tc := range []struct {
		name  string
		probe streamScript
		code  int
		say   string
	}{
		{"unknown", streamScript{openErr: localclient.ErrNotFound}, exitNoHeadless, `no headless session named "claude"`},
		{"open error", streamScript{openErr: errors.New("connection refused")}, exitDriveFailure, `failed to read session "claude"'s log before sending`},
		{"dropped", streamScript{events: []localclient.ResponseEvent{logEvent("[text] turn one", 30)}}, exitDriveFailure, `failed to read session "claude"'s log before sending`},
	} {
		f := &fakeDriveClient{statusSnap: headlessSnap(contracts.HeadlessStatusIdle), probe: tc.probe}
		d, _, errb := driveDepsFor(f)
		d.In = strings.NewReader("go")
		if code := Send(d, "claude", "", "", false); code != tc.code {
			t.Errorf("%s: Send code = %d, want %d", tc.name, code, tc.code)
		}
		if len(f.sendMsgs) != 0 || f.streamIdx != 0 {
			t.Errorf("%s: sent %v and opened the stream %d times, want neither", tc.name, f.sendMsgs, f.streamIdx)
		}
		if !strings.Contains(errb.String(), tc.say) {
			t.Errorf("%s: stderr = %q, want %q", tc.name, errb.String(), tc.say)
		}
	}
}

// A kill during the probe exits 130 having sent nothing, so there is no turn to interrupt.
func TestSendKilledDuringProbe(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
		probe:      streamScript{blockUntilCancel: true},
	}
	d, _, _ := driveDepsFor(f)
	d.In = strings.NewReader("go")
	sig := make(chan os.Signal, 1)
	sig <- syscall.SIGINT
	d.Signals = sig
	if code := Send(d, "claude", "", "", false); code != exitSendKilled {
		t.Fatalf("Send code = %d, want %d (killed)", code, exitSendKilled)
	}
	if len(f.sendMsgs) != 0 || len(f.interruptCalls) != 0 {
		t.Errorf("sent %v, interrupted %v, want neither", f.sendMsgs, f.interruptCalls)
	}
}

func TestSendKillFiresInterrupt(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusBusy),
		streams:    []streamScript{{blockUntilCancel: true}}, // never yields a result
	}
	d, _, errb := driveDepsFor(f)
	d.In = strings.NewReader("go")
	sig := make(chan os.Signal, 1)
	f.onSend = func() { sig <- syscall.SIGINT } // once the turn is sent: the watcher observes it and cancels
	d.Signals = sig

	if code := Send(d, "claude", "", "", false); code != 130 {
		t.Fatalf("Send code = %d, want 130 (killed)", code)
	}
	if len(f.interruptCalls) != 1 {
		t.Errorf("interrupt calls = %v, want exactly one (a killed send must not strand the turn)", f.interruptCalls)
	}
	if !strings.Contains(errb.String(), "Interrupted") {
		t.Errorf("stderr = %q, want the Interrupted line", errb.String())
	}
}

func TestSendErrorResultToStderr(t *testing.T) {
	f := &fakeDriveClient{
		statusSnap: headlessSnap(contracts.HeadlessStatusIdle),
		streams:    []streamScript{{events: []localclient.ResponseEvent{resultEvent("it broke", true, false)}}},
	}
	d, out, errb := driveDepsFor(f)
	d.In = strings.NewReader("go")
	wrote := false
	d.WriteFile = func(string, []byte, os.FileMode) error { wrote = true; return nil }
	if code := Send(d, "claude", "", "/tmp/resp", false); code != 1 {
		t.Fatalf("Send code = %d, want 1 on an error result", code)
	}
	if out.Len() != 0 {
		t.Errorf("stdout = %q, want empty on an error result", out.String())
	}
	if !strings.Contains(errb.String(), "it broke") {
		t.Errorf("stderr = %q, want the error text", errb.String())
	}
	if wrote {
		t.Error("response file was written on an error result, want it left unwritten")
	}
}

func TestSendPersistentStreamFailureGivesUp(t *testing.T) {
	scripts := make([]streamScript, maxStreamAttempts+2)
	for i := range scripts {
		scripts[i] = streamScript{openErr: errors.New("connection refused")}
	}
	f := &fakeDriveClient{statusSnap: headlessSnap(contracts.HeadlessStatusIdle), streams: scripts}
	d, _, errb := driveDepsFor(f)
	d.In = strings.NewReader("go")
	if code := Send(d, "claude", "", "", false); code != 1 {
		t.Fatalf("Send code = %d, want 1 after persistent stream failure (never hang)", code)
	}
	if !strings.Contains(errb.String(), "failed to open response stream") {
		t.Errorf("stderr = %q, want the give-up line", errb.String())
	}
}

// V09: a run of drops that never carries a terminal result gives up naming the state the user's
// session is in and the command that checks it — not the reconnect machinery that ran out.
func TestSendPersistentDropNamesTheSessionsState(t *testing.T) {
	// Each script opens, yields nothing and closes: a drop with no progress, so the attempt ceiling
	// trips rather than resetting.
	scripts := make([]streamScript, maxStreamAttempts+2)
	f := &fakeDriveClient{statusSnap: headlessSnap(contracts.HeadlessStatusIdle), streams: scripts}
	d, _, errb := driveDepsFor(f)
	d.In = strings.NewReader("go")
	if code := Send(d, "claude", "", "", false); code != 1 {
		t.Fatalf("Send code = %d, want 1 after repeated drops (never hang)", code)
	}
	got := errb.String()
	if !strings.Contains(got, `lost contact with session "claude"`) || !strings.Contains(got, "kc session status claude") {
		t.Errorf("stderr = %q, want the session's state plus the command that checks it", got)
	}
	for _, mechanism := range []string{"stream", "dropped", "offset"} {
		if strings.Contains(got, mechanism) {
			t.Errorf("stderr = %q, must not name the internal %q", got, mechanism)
		}
	}
}

// --- interrupt ---

func TestInterruptHeadlessOK(t *testing.T) {
	f := &fakeDriveClient{statusSnap: headlessSnap(contracts.HeadlessStatusBusy)}
	d, _, _ := driveDepsFor(f)
	if code := Interrupt(d, "claude"); code != 0 {
		t.Fatalf("Interrupt code = %d, want 0", code)
	}
	if len(f.interruptCalls) != 1 {
		t.Errorf("interrupt calls = %v, want one", f.interruptCalls)
	}
}

func TestInterruptInteractiveRefused(t *testing.T) {
	f := &fakeDriveClient{statusSnap: interactiveSnap(false)}
	d, _, errb := driveDepsFor(f)
	if code := Interrupt(d, "claude"); code != 4 {
		t.Fatalf("Interrupt code = %d, want 4 (headless-only)", code)
	}
	if len(f.interruptCalls) != 0 {
		t.Errorf("interrupt acted on an interactive session (%v), want none", f.interruptCalls)
	}
	if !strings.Contains(errb.String(), "headless-only") {
		t.Errorf("stderr = %q, want the headless-only line", errb.String())
	}
}

// --- status ---

func TestStatusHeadlessRender(t *testing.T) {
	turn := 3
	sid, agent, model := "sess-abc", "reviewer", "opus"
	status := contracts.HeadlessStatusBusy
	snap := contracts.StatusSnapshot{
		Name: "claude-2", Mode: contracts.SessionModeHeadless, Cwd: "/work/proj",
		LastActivityAt: time.Date(2026, 7, 11, 11, 58, 0, 0, time.UTC),
		Status:         &status, Turn: &turn, SessionId: &sid, Agent: &agent, Model: &model,
		Title: "review the worker diff",
	}
	f := &fakeDriveClient{statusSnap: snap}
	d, out, _ := driveDepsFor(f)
	if code := Status(d, "claude-2", false); code != 0 {
		t.Fatalf("Status code = %d, want 0", code)
	}
	s := out.String()
	for _, want := range []string{"headless", "Working", "Status:", "busy", "Turn:", "3", "sess-abc", "reviewer", "opus", "2 minutes ago", "Title:         review the worker diff"} {
		if !strings.Contains(s, want) {
			t.Errorf("headless render missing %q; got:\n%s", want, s)
		}
	}
}

func TestStatusInteractiveRender(t *testing.T) {
	snap := interactiveSnap(true)
	snap.LastActivityAt = time.Date(2026, 7, 11, 12, 0, 0, 0, time.UTC)
	snap.Title = "fix the auth flow"
	f := &fakeDriveClient{statusSnap: snap}
	d, out, _ := driveDepsFor(f)
	if code := Status(d, "claude", false); code != 0 {
		t.Fatalf("Status code = %d, want 0", code)
	}
	s := out.String()
	if !strings.Contains(s, "interactive") || !strings.Contains(s, "Connected") {
		t.Errorf("interactive render = %q, want mode + Connected", s)
	}
	// The title line is part of the SHARED header — rendered for the interactive kind exactly as
	// for the headless one (TestStatusHeadlessRender), verbatim from the snapshot.
	if !strings.Contains(s, "Title:         fix the auth flow") {
		t.Errorf("interactive render missing the title line; got:\n%s", s)
	}
	if strings.Contains(s, "Turn:") || strings.Contains(s, "Session ID:") {
		t.Errorf("interactive render leaked headless facts:\n%s", s)
	}
}

func TestStatusNotConnectedRender(t *testing.T) {
	f := &fakeDriveClient{statusSnap: interactiveSnap(false)}
	d, out, _ := driveDepsFor(f)
	Status(d, "claude", false)
	if !strings.Contains(out.String(), "Not connected") {
		t.Errorf("render = %q, want Not connected when no tmux client is attached", out.String())
	}
}

func TestStatusJSON(t *testing.T) {
	status := contracts.HeadlessStatusIdle
	snap := contracts.StatusSnapshot{Name: "claude", Mode: contracts.SessionModeHeadless, Cwd: "/work/proj", Status: &status}
	f := &fakeDriveClient{statusSnap: snap}
	d, out, _ := driveDepsFor(f)
	if code := Status(d, "claude", true); code != 0 {
		t.Fatalf("Status --output=json code = %d, want 0", code)
	}
	s := out.String()
	if !strings.Contains(s, `"mode": "headless"`) || !strings.Contains(s, `"status": "idle"`) {
		t.Errorf("json output = %q, want the raw snapshot fields", s)
	}
	if strings.Contains(s, "Working") || strings.Contains(s, "Directory:") {
		t.Errorf("json output = %q, want NO human decoration", s)
	}
}

func TestStatusUnknown(t *testing.T) {
	f := &fakeDriveClient{statusErr: localclient.ErrNotFound}
	d, _, errb := driveDepsFor(f)
	if code := Status(d, "ghost", false); code != 4 {
		t.Fatalf("Status code = %d, want 4 (no such session)", code)
	}
	if !strings.Contains(errb.String(), "no session named") {
		t.Errorf("stderr = %q, want the no-such-session line", errb.String())
	}
}

// --- end ---

func TestEndCallsDelete(t *testing.T) {
	f := &fakeDriveClient{}
	d, _, _ := driveDepsFor(f)
	if code := End(d, "claude"); code != 0 {
		t.Fatalf("End code = %d, want 0", code)
	}
	if len(f.endCalls) != 1 || f.endCalls[0] != "claude" {
		t.Errorf("end calls = %v, want [claude]", f.endCalls)
	}
}

func TestEndFailure(t *testing.T) {
	f := &fakeDriveClient{endErr: errors.New("boom")}
	d, _, errb := driveDepsFor(f)
	if code := End(d, "claude"); code != 1 {
		t.Fatalf("End code = %d, want 1 on failure", code)
	}
	if !strings.Contains(errb.String(), "failed to end session") {
		t.Errorf("stderr = %q, want the end-failure line", errb.String())
	}
}

// --- headless excluded from the reconnect/attach picker (slice 075) ---

// TestHeadlessExcludedFromPicker: a headless session in the calling cwd is filtered out of BOTH
// in-worker views of the list that can reach a tmux attach — the bare routing predicate and the
// Reconnect tab's rows; an interactive sibling in the same cwd is kept.
func TestHeadlessExcludedFromPicker(t *testing.T) {
	pwd := "/work/proj"
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "claude", Mode: contracts.SessionModeInteractive, State: contracts.SessionStateRunning, Cwd: pwd},
		{Name: "claude-2", Mode: contracts.SessionModeHeadless, State: contracts.SessionStateRunning, Cwd: pwd},
	}}

	running := runningInCwd(resp, pwd, nil)
	if len(running) != 1 || running[0].Name != "claude" {
		t.Errorf("runningInCwd = %v, want only the interactive claude (headless excluded)", running)
	}
	if got := rowNames(buildSessionRows(resp, nil)); len(got) != 1 || got[0] != "claude" {
		t.Errorf("Reconnect rows = %v, want only the interactive claude", got)
	}
}

// TestHeadlessExcludedFromTheReconnectTabEndToEnd drives the exclusion through the real `--ui`
// entrypoint: the tab the operator sees must not offer a name they cannot attach. The two names are
// deliberately non-prefixing so a Contains assertion cannot pass on the wrong row.
func TestHeadlessExcludedFromTheReconnectTabEndToEnd(t *testing.T) {
	at := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	client := &fakeClient{listResp: contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "tmux-one", Mode: contracts.SessionModeInteractive, State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: at},
		{Name: "driven-one", Mode: contracts.SessionModeHeadless, State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: at},
	}}}
	var attached []string
	var runs pickerRun
	d, _, _ := baseDeps(client, &attached, true)
	d.RunPicker = runs.runner("esc")

	if code := Connect(d, ConnectUI); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	got := rowNames(runs.only(t).sessions)
	if contains(got, "driven-one") {
		t.Errorf("Reconnect rows = %v, must exclude the headless session (it has no tmux to attach)", got)
	}
	if !contains(got, "tmux-one") {
		t.Errorf("Reconnect rows = %v, want the interactive session kept", got)
	}
}

// TestHeadlessOnlyEnvDoesNotDeadEnd is the case unifying the localhost list makes reachable: a cwd
// whose ONLY sessions are headless. The routing predicate sees 0, so bare `kc session` creates rather
// than picking, and `--ui` still opens with an empty Reconnect tab beside a usable New tab — never a
// dead end, and never an attach of a tmux-less session.
func TestHeadlessOnlyEnvDoesNotDeadEnd(t *testing.T) {
	at := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	resp := contracts.SessionListResponse{Sessions: []contracts.SessionView{
		{Name: "driven-one", Mode: contracts.SessionModeHeadless, State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: at},
		{Name: "driven-two", Mode: contracts.SessionModeHeadless, State: contracts.SessionStateRunning, Cwd: testPwd, LastActivityAt: at},
	}}

	t.Run("bare creates", func(t *testing.T) {
		client := &fakeClient{listResp: resp, startResp: contracts.SessionOpResult{Name: "claude-2"}}
		var attached []string
		d, _, _ := baseDeps(client, &attached, true)
		d.RunPicker = noPicker(t, "a headless-only cwd counts as 0 running -> create fresh")
		if code := Connect(d, ConnectAuto); code != 0 {
			t.Fatalf("exit = %d, want 0", code)
		}
		if client.startCalls != 1 {
			t.Errorf("Start called %d times, want 1", client.startCalls)
		}
	})

	t.Run("--ui opens with an empty Reconnect tab", func(t *testing.T) {
		client := &fakeClient{listResp: resp, cwds: []string{"KubeCoder"}}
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
		if len(m.folders) == 0 {
			t.Error("New rows are empty; the tab must always offer at least the target row")
		}
		if len(attached) != 0 || client.startCalls != 0 {
			t.Errorf("attached=%v startCalls=%d, want none on Esc", attached, client.startCalls)
		}
	})
}

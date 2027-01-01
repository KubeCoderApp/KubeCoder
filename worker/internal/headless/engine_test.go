package headless

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// --- shared test seams -------------------------------------------------------

// useStateDir points the worker's private state dir (registry + headless-log subdir) at a t.TempDir()
// for the test, so no test touches the real /var/lib/kubecoder-worker.
func useStateDir(t *testing.T) {
	t.Helper()
	prev := session.SetStateDir(t.TempDir())
	t.Cleanup(func() { session.SetStateDir(prev) })
}

func testConfig() *config.Config {
	return &config.Config{WorkRoot: "/work", Env: contracts.WorkerEnvConfig{Cwd: "proj"}}
}

// fakeProcess is a scripted process: the test emits stdout lines; CloseStdin/Kill close the line
// channel (modelling the process exiting on stdin-close or a signal).
type fakeProcess struct {
	lines     chan string
	closeOnce sync.Once
	killed    chan struct{}
	killOnce  sync.Once
	mu        sync.Mutex
	stdin     bool

	// written receives every message written into stdin after the spawn's own, and envelopes is each
	// one's envelope as written; onWrite, when set, answers one.
	written   chan string
	envelopes []string
	onWrite   func(message string)

	// onCloseStdin and onKill, when set, run as the engine closes stdin and as it kills the process.
	onCloseStdin func()
	onKill       func()
}

// The line buffer holds the longest committed capture whole, so a test can script a turn without a
// second goroutine racing the engine's own teardown of the channel.
func newFakeProcess() *fakeProcess {
	return &fakeProcess{lines: make(chan string, 256), killed: make(chan struct{}), written: make(chan string, 8)}
}
func (f *fakeProcess) emit(line string)     { f.lines <- line }
func (f *fakeProcess) closeLines()          { f.closeOnce.Do(func() { close(f.lines) }) }
func (f *fakeProcess) Lines() <-chan string { return f.lines }
func (f *fakeProcess) WriteEnvelope(envelope []byte) error {
	var decoded struct {
		Message struct {
			Content string `json:"content"`
		} `json:"message"`
	}
	if err := json.Unmarshal(envelope, &decoded); err != nil {
		return err
	}
	f.mu.Lock()
	f.envelopes = append(f.envelopes, string(envelope))
	f.mu.Unlock()
	f.written <- decoded.Message.Content
	if f.onWrite != nil {
		f.onWrite(decoded.Message.Content)
	}
	return nil
}

// writtenEnvelopes is every envelope written into stdin after the spawn's own, in order.
func (f *fakeProcess) writtenEnvelopes() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.envelopes)
}

// hook is the hook f.mu guards at *at.
func (f *fakeProcess) hook(at *func()) func() {
	f.mu.Lock()
	defer f.mu.Unlock()
	return *at
}

// setHook sets the fake's hook at *at, under the mutex the fake reads it under.
func (f *fakeProcess) setHook(at *func(), hook func()) {
	f.mu.Lock()
	defer f.mu.Unlock()
	*at = hook
}

// stdinClosed reports whether the engine has closed the process's stdin.
func (f *fakeProcess) stdinClosed() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.stdin
}

// nextWrite is the next message written into stdin after the spawn's own.
func (f *fakeProcess) nextWrite(t *testing.T) string {
	t.Helper()
	select {
	case message := <-f.written:
		return message
	case <-time.After(2 * time.Second):
		t.Fatal("nothing was written into stdin within 2s")
		return ""
	}
}
func (f *fakeProcess) CloseStdin() error {
	if hook := f.hook(&f.onCloseStdin); hook != nil {
		hook()
	}
	f.mu.Lock()
	f.stdin = true
	f.mu.Unlock()
	f.closeLines()
	return nil
}
func (f *fakeProcess) Wait() error { return nil }
func (f *fakeProcess) Kill() {
	if hook := f.hook(&f.onKill); hook != nil {
		hook()
	}
	f.killOnce.Do(func() { close(f.killed) })
	f.closeLines()
}

// waitKilled blocks until the process has been killed, failing the test if that never happens: the
// turn ctx delivers the kill asynchronously, so an immediate read would be a race.
func (f *fakeProcess) waitKilled(t *testing.T) {
	t.Helper()
	select {
	case <-f.killed:
	case <-time.After(2 * time.Second):
		t.Fatal("the in-flight process was not killed within 2s")
	}
}

type spawnCall struct {
	ctx    context.Context
	argv   []string
	cwd    string
	env    []string
	scope  *sandbox.Scope
	prompt string
}

// fakeSpawner records each spawn and hands out a fresh fakeProcess (fetched by the test via next).
// A non-nil hold parks fn after the process is published, so a test can drive the interleave where
// the turn ctx is cancelled before runTurn's s.proc assignment lands.
type fakeSpawner struct {
	mu    sync.Mutex
	calls []spawnCall
	procs chan *fakeProcess
	err   error
	hold  chan struct{}
}

func newFakeSpawner() *fakeSpawner { return &fakeSpawner{procs: make(chan *fakeProcess, 8)} }

func (s *fakeSpawner) fn(ctx context.Context, argv []string, cwd string, env []string, scope *sandbox.Scope, prompt string) (process, error) {
	s.mu.Lock()
	s.calls = append(s.calls, spawnCall{ctx: ctx, argv: argv, cwd: cwd, env: env, scope: scope, prompt: prompt})
	err := s.err
	hold := s.hold
	s.mu.Unlock()
	if err != nil {
		return nil, err
	}
	p := newFakeProcess()
	// Mirror osSpawn: the turn ctx owns the kill from the moment the process exists, independent of
	// whatever the engine does with the returned process (process.go:193-197).
	go func() {
		<-ctx.Done()
		p.Kill()
	}()
	s.procs <- p
	if hold != nil {
		<-hold
	}
	return p, nil
}

func (s *fakeSpawner) next(t *testing.T) *fakeProcess {
	t.Helper()
	select {
	case p := <-s.procs:
		return p
	case <-time.After(2 * time.Second):
		t.Fatal("no spawn within 2s")
		return nil
	}
}

func (s *fakeSpawner) lastCall(t *testing.T) spawnCall {
	t.Helper()
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.calls) == 0 {
		t.Fatal("no spawn calls recorded")
	}
	return s.calls[len(s.calls)-1]
}

func newTestEngine(t *testing.T) (*Engine, *fakeSpawner) {
	t.Helper()
	return newTestEngineWith(t, testConfig())
}

// newTestEngineWith is newTestEngine over a caller-built config — what a test that varies the
// environment's own capabilities (rather than the create request) needs.
func newTestEngineWith(t *testing.T, cfg *config.Config) (*Engine, *fakeSpawner) {
	t.Helper()
	useStateDir(t)
	e := NewEngine(cfg, session.NewNameAuthority())
	sp := newFakeSpawner()
	e.spawn = sp.fn
	return e, sp
}

// collect ranges a response stream to close, bucketing the events.
func collect(t *testing.T, ch <-chan Event) (logs []contracts.LogEvent, result *contracts.ResultEvent, incomplete *contracts.HeadlessStatus) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		defer close(done)
		for ev := range ch {
			switch ev.Kind {
			case EventLog:
				logs = append(logs, ev.Log)
			case EventResult:
				r := ev.Result
				result = &r
			case EventIncomplete:
				s := ev.Status
				incomplete = &s
			}
		}
	}()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("stream did not close within 3s")
	}
	return
}

func hasSession(e *Engine, name string) bool {
	for _, v := range e.ListViews() {
		if v.Name == name {
			return true
		}
	}
	return false
}

// runOneTurn drives a session through a complete turn and returns after it resolves. The lines are
// the shim's own answer rather than literals, so every happy-path engine test consumes the bytes a
// real `claude` process emits: `--resume` pins the session id the stream carries and an unscripted
// prompt comes back as the answer, which is how the caller's (sessionID, result) pair survives.
func runOneTurn(t *testing.T, e *Engine, sp *fakeSpawner, name, sessionID, result string) {
	t.Helper()
	lines, _ := shimTurn{opts: argvOptions{resume: sessionID}, prompt: result}.run(t)
	if err := e.Send(name, result, false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	for _, line := range lines {
		p.emit(line)
	}
	ch, err := e.StreamResponse(context.Background(), name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	collect(t, ch)
}

// --- status machine ----------------------------------------------------------

func TestCreateReturnsIdleSnapshot(t *testing.T) {
	e, _ := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if snap.Name != "claude" {
		t.Errorf("first name = %q, want claude", snap.Name)
	}
	if snap.Mode != contracts.SessionModeHeadless {
		t.Errorf("mode = %q, want headless", snap.Mode)
	}
	if snap.Status == nil || *snap.Status != contracts.HeadlessStatusIdle {
		t.Errorf("status = %v, want idle", snap.Status)
	}
	if snap.SessionId != nil {
		t.Errorf("sessionId = %v, want nil on a create that carried no resume", snap.SessionId)
	}
	if snap.Turn == nil || *snap.Turn != 0 {
		t.Errorf("turn = %v, want 0", snap.Turn)
	}
	// The required title, derived at create time: no captured sessionId yet, so it is the name.
	if snap.Title != "claude" {
		t.Errorf("title = %q, want the session name (no transcript yet)", snap.Title)
	}
}

// TS-215-01 (V10): `sessionId` is the conversation a session is bound to, so a create carrying
// `resume` reports it before any turn runs — on the create snapshot and on the unified list alike,
// which is what lets a caller resuming after a pod restart assert the conversation on its first send.
func TestCreateWithResumeReportsTheBoundConversation(t *testing.T) {
	e, _ := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{Resume: ptr("prior-id")})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if snap.SessionId == nil || *snap.SessionId != "prior-id" {
		t.Fatalf("create snapshot sessionId = %v, want the resume id", snap.SessionId)
	}
	views := e.ListViews()
	if len(views) != 1 {
		t.Fatalf("ListViews len = %d, want 1", len(views))
	}
	if views[0].SessionId == nil || *views[0].SessionId != "prior-id" {
		t.Errorf("view sessionId = %v, want the resume id", views[0].SessionId)
	}
}

// TS-215-02 (V10): the engine holds ONE id, so the id a turn's stream reports overwrites the create's
// resume seed and the next spawn resumes what the stream last said — a resume the binary could not
// honour, or a `/clear` that re-minted the conversation, self-corrects on the turn that discovers it.
func TestTurnIDOverwritesTheResumeSeed(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{Resume: ptr("prior-id")})
	runOneTurn(t, e, sp, snap.Name, "re-minted", "done")

	s, _ := e.GetSession(context.Background(), snap.Name, nil)
	if s.SessionId == nil || *s.SessionId != "re-minted" {
		t.Fatalf("sessionId after the turn = %v, want the id the stream reported", s.SessionId)
	}
	if err := e.Send(snap.Name, "again", false); err != nil {
		t.Fatalf("second Send: %v", err)
	}
	p := sp.next(t)
	argv := sp.lastCall(t).argv
	resumed := ""
	for i := 0; i+1 < len(argv); i++ {
		if argv[i] == "--resume" {
			resumed = argv[i+1]
		}
	}
	if resumed != "re-minted" {
		t.Errorf("second turn resumed %q, want the id the first turn reported", resumed)
	}
	p.emit(`{"type":"result","result":"ok","session_id":"re-minted"}`)
	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	collect(t, ch)
}

func TestSendFlipsBusySynchronously(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "hi", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	// Synchronously busy the instant Send returns (before the answer).
	s, _ := e.GetSession(context.Background(), snap.Name, nil)
	if s.Status == nil || *s.Status != contracts.HeadlessStatusBusy {
		t.Fatalf("status right after Send = %v, want busy", s.Status)
	}
	// Resolve so the turn goroutine winds down.
	p := sp.next(t)
	p.emit(`{"type":"result","result":"ok","session_id":"s"}`)
	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	collect(t, ch)
}

func TestSendToBusyErrors(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "first", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	if err := e.Send(snap.Name, "second", false); !IsBusy(err) {
		t.Fatalf("second Send err = %v, want ErrBusy (no enqueue)", err)
	}
	p.emit(`{"type":"result","result":"ok"}`)
	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	collect(t, ch)
}

func TestSendUnknownSession(t *testing.T) {
	e, _ := newTestEngine(t)
	if err := e.Send("ghost", "hi", false); !IsUnknownSession(err) {
		t.Fatalf("Send to unknown = %v, want ErrUnknownSession", err)
	}
}

func TestTurnIncrementsTurnAndCapturesSessionID(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	runOneTurn(t, e, sp, snap.Name, "sess-9", "done")

	s, _ := e.GetSession(context.Background(), snap.Name, nil)
	if s.Status == nil || *s.Status != contracts.HeadlessStatusIdle {
		t.Errorf("status after turn = %v, want idle", s.Status)
	}
	if s.Turn == nil || *s.Turn != 1 {
		t.Errorf("turn = %v, want 1", s.Turn)
	}
	if s.SessionId == nil || *s.SessionId != "sess-9" {
		t.Errorf("sessionId = %v, want sess-9", s.SessionId)
	}
}

// TS-160-01 (V01, V02): a turn that ends with a terminal result cancels its turn ctx, so osSpawn's
// watcher goroutine ends with the turn instead of parking on <-ctx.Done() for the daemon's lifetime.
// waitKilled cannot witness this — runTurn kills the process directly on every terminal path — so the
// assertion reads the spawned ctx itself.
func TestTerminalTurnCancelsTurnCtx(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	runOneTurn(t, e, sp, snap.Name, "sess-1", "done")

	if err := sp.lastCall(t).ctx.Err(); err == nil {
		t.Fatal("the spawned turn ctx is still live after a resolved turn: its watcher goroutine parks for the daemon's lifetime")
	}
}

func TestInterruptMarksInterrupted(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "long task", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	p.emit(`{"type":"system","subtype":"init","session_id":"s"}`) // in flight, no result

	if err := e.Interrupt(snap.Name); err != nil {
		t.Fatalf("Interrupt: %v", err)
	}
	p.waitKilled(t)

	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	_, res, _ := collect(t, ch)
	if res == nil || res.Interrupted == nil || !*res.Interrupted {
		t.Fatalf("result = %+v, want interrupted=true", res)
	}
	if res.Turn != 1 {
		t.Errorf("interrupted turn = %d, want 1", res.Turn)
	}
	s, _ := e.GetSession(context.Background(), snap.Name, nil)
	if s.Status == nil || *s.Status != contracts.HeadlessStatusIdle {
		t.Errorf("status after interrupt = %v, want idle", s.Status)
	}
}

// TestInterruptBeforeProcAssignmentInterrupts pins the interleave the fake used to lose: the turn ctx
// is cancelled while runTurn is still inside spawn, so Interrupt finds s.proc nil and the cancelled
// ctx is the only thing that can end the turn. The spawn hold makes that ordering deterministic
// rather than the scheduling luck that flaked in CI.
func TestInterruptBeforeProcAssignmentInterrupts(t *testing.T) {
	e, sp := newTestEngine(t)
	sp.hold = make(chan struct{})
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "long task", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t) // published, but runTurn is parked in spawn: s.proc is still nil

	if err := e.Interrupt(snap.Name); err != nil {
		t.Fatalf("Interrupt: %v", err)
	}
	p.waitKilled(t)
	close(sp.hold) // the turn is already doomed; let the spawn return

	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	_, res, _ := collect(t, ch)
	if res == nil || res.Interrupted == nil || !*res.Interrupted {
		t.Fatalf("result = %+v, want interrupted=true", res)
	}
	s, _ := e.GetSession(context.Background(), snap.Name, nil)
	if s.Status == nil || *s.Status != contracts.HeadlessStatusIdle {
		t.Errorf("status after interrupt = %v, want idle", s.Status)
	}
}

func TestInterruptIdleIsNoOp(t *testing.T) {
	e, _ := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Interrupt(snap.Name); err != nil {
		t.Fatalf("interrupt of an idle session should be a no-op, got %v", err)
	}
	s, _ := e.GetSession(context.Background(), snap.Name, nil)
	if s.Status == nil || *s.Status != contracts.HeadlessStatusIdle {
		t.Errorf("status = %v, want idle (unchanged)", s.Status)
	}
}

func TestSpawnFailureBecomesError(t *testing.T) {
	e, sp := newTestEngine(t)
	sp.err = os.ErrPermission
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	_, res, _ := collect(t, ch)
	if res == nil || res.IsError == nil || !*res.IsError {
		t.Fatalf("spawn failure result = %+v, want isError=true", res)
	}
	s, _ := e.GetSession(context.Background(), snap.Name, nil)
	if s.Status == nil || *s.Status != contracts.HeadlessStatusError {
		t.Errorf("status after spawn failure = %v, want error", s.Status)
	}
}

// --- response stream ---------------------------------------------------------

func TestResponseStreamLogsThenResultWithOffsets(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	runOneTurn(t, e, sp, snap.Name, "s", "ok")

	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	logs, res, inc := collect(t, ch)
	if inc != nil {
		t.Fatalf("unbounded stream ended with incomplete = %v", inc)
	}
	if len(logs) < 2 {
		t.Fatalf("expected ≥2 log events (init + result lines), got %d: %v", len(logs), logs)
	}
	if res == nil || res.Turn != 1 {
		t.Fatalf("terminal result = %+v, want turn 1", res)
	}
	// Offsets equal the cumulative on-disk byte positions (each line + its newline), the message
	// line among them.
	exp := 0
	for _, ev := range streamFrom(t, e, snap.Name, 0) {
		if ev.Kind == EventResult {
			continue
		}
		exp += len(lineOf(ev)) + 1
		if offsetOf(ev) != exp {
			t.Errorf("%s offset = %d, want %d (cumulative bytes)", ev.Kind, offsetOf(ev), exp)
		}
	}
	fi, err := os.Stat(filepath.Join(session.HeadlessLogDir(), snap.Name+".log"))
	if err != nil {
		t.Fatalf("stat log: %v", err)
	}
	if int(fi.Size()) != exp {
		t.Errorf("final offset %d != on-disk size %d", exp, fi.Size())
	}
}

func TestResponseStreamReconnectOffset(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	runOneTurn(t, e, sp, snap.Name, "s", "ok")

	// Full replay from 0.
	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	full, _, _ := collect(t, ch)
	if len(full) < 2 {
		t.Fatalf("full replay had %d logs, want ≥2", len(full))
	}
	// Reconnect from the first line's offset — resumes exactly (no gap, no dup).
	ch2, _ := e.StreamResponse(context.Background(), snap.Name, nil, full[0].Offset)
	resumed, res, _ := collect(t, ch2)
	if len(resumed) != len(full)-1 {
		t.Fatalf("resumed %d logs, want %d (skip the first)", len(resumed), len(full)-1)
	}
	if resumed[0].Offset != full[1].Offset || resumed[0].Line != full[1].Line {
		t.Errorf("resume gap/dup: got %+v, want %+v", resumed[0], full[1])
	}
	if res == nil {
		t.Error("reconnect after finish must still deliver the buffered result event")
	}
}

func TestResponseStreamBoundedIncomplete(t *testing.T) {
	e, sp := newTestEngine(t)
	fire := make(chan time.Time, 1)
	e.after = func(time.Duration) <-chan time.Time { return fire }

	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	sp.next(t) // busy, no terminal emitted

	wm := 50
	ch, _ := e.StreamResponse(context.Background(), snap.Name, &wm, 0)
	fire <- time.Unix(0, 0) // trip the waitMs bound

	_, res, inc := collect(t, ch)
	if res != nil {
		t.Fatalf("bounded stream should not deliver a result, got %+v", res)
	}
	if inc == nil || *inc != contracts.HeadlessStatusBusy {
		t.Fatalf("bounded stream incomplete status = %v, want busy", inc)
	}
	_ = e.End(snap.Name) // wind down the still-running turn
}

func TestResponseStreamContextCancel(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	sp.next(t) // busy, no terminal

	ctx, cancel := context.WithCancel(context.Background())
	ch, _ := e.StreamResponse(ctx, snap.Name, nil, 0)
	cancel()
	_, res, inc := collect(t, ch) // must close promptly on cancel
	if res != nil || inc != nil {
		t.Errorf("cancelled stream delivered res=%v inc=%v, want neither", res, inc)
	}
	_ = e.End(snap.Name)
}

func TestStreamUnknownSession(t *testing.T) {
	e, _ := newTestEngine(t)
	if _, err := e.StreamResponse(context.Background(), "ghost", nil, 0); !IsUnknownSession(err) {
		t.Fatalf("stream of unknown = %v, want ErrUnknownSession", err)
	}
}

// --- get_log -----------------------------------------------------------------

func TestGetLogHeadTail(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	runOneTurn(t, e, sp, snap.Name, "s", "ok")

	all, err := e.GetLog(snap.Name, 0, 0)
	if err != nil {
		t.Fatalf("GetLog: %v", err)
	}
	if len(all.Lines) < 2 {
		t.Fatalf("full log had %d lines, want ≥2", len(all.Lines))
	}
	head, _ := e.GetLog(snap.Name, 1, 0)
	if len(head.Lines) != 1 || head.Lines[0] != all.Lines[0] {
		t.Errorf("head=1 = %v, want first line", head.Lines)
	}
	tail, _ := e.GetLog(snap.Name, 0, 1)
	if len(tail.Lines) != 1 || tail.Lines[0] != all.Lines[len(all.Lines)-1] {
		t.Errorf("tail=1 = %v, want last line", tail.Lines)
	}
}

func TestGetSessionWakesOnIdle(t *testing.T) {
	e, sp := newTestEngine(t)
	// A never-firing waitMs timer, so the wake must come from the busy→idle transition, not timeout.
	e.after = func(time.Duration) <-chan time.Time { return make(chan time.Time) }

	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)

	wm := 10_000
	done := make(chan contracts.StatusSnapshot, 1)
	go func() {
		s, _ := e.GetSession(context.Background(), snap.Name, &wm)
		done <- s
	}()

	p.emit(`{"type":"result","result":"ok"}`) // resolve → busy transitions to idle

	select {
	case s := <-done:
		if s.Status == nil || *s.Status != contracts.HeadlessStatusIdle {
			t.Fatalf("wake-on-idle returned status %v, want idle", s.Status)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("GetSession(waitMs) did not wake on the idle transition")
	}
}

// --- unified list / end ------------------------------------------------------

func TestListViewsCarryHeadlessMode(t *testing.T) {
	e, _ := newTestEngine(t)
	e.Create(contracts.HeadlessCreateRequest{})
	e.Create(contracts.HeadlessCreateRequest{})
	views := e.ListViews()
	if len(views) != 2 {
		t.Fatalf("ListViews len = %d, want 2", len(views))
	}
	for _, v := range views {
		if v.Mode != contracts.SessionModeHeadless {
			t.Errorf("view %q mode = %q, want headless", v.Name, v.Mode)
		}
		if v.State != contracts.SessionStateRunning {
			t.Errorf("view %q state = %q, want running", v.Name, v.State)
		}
		if v.Title != v.Name {
			t.Errorf("view %q title = %q, want the session name (no transcript yet)", v.Name, v.Title)
		}
		if v.SessionId != nil {
			t.Errorf("view %q sessionId = %v, want nil while it is bound to no conversation", v.Name, v.SessionId)
		}
	}
}

func TestEndTearsDownAndDeletesLog(t *testing.T) {
	e, _ := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	paths := []string{filepath.Join(session.HeadlessLogDir(), snap.Name+".log"), rawPath(snap.Name)}
	for _, p := range paths {
		if _, err := os.Stat(p); err != nil {
			t.Fatalf("%s should exist after create: %v", p, err)
		}
	}
	if err := e.End(snap.Name); err != nil {
		t.Fatalf("End: %v", err)
	}
	if hasSession(e, snap.Name) {
		t.Error("session still listed after End")
	}
	for _, p := range paths {
		if _, err := os.Stat(p); !os.IsNotExist(err) {
			t.Errorf("%s not deleted after End (stat err = %v)", p, err)
		}
	}
	// Idempotent.
	if err := e.End(snap.Name); err != nil {
		t.Errorf("second End should be a no-op, got %v", err)
	}
	// Name released back to the authority.
	snap2, _ := e.Create(contracts.HeadlessCreateRequest{})
	if snap2.Name != snap.Name {
		t.Errorf("name %q not released (reallocated %q)", snap.Name, snap2.Name)
	}
}

// TestEndDuringInFlightTurnDoesNotCorruptReusedLog is the regression for the round-1 finding: End on
// a session with a turn still in flight must neutralise the orphaned turn's writes BEFORE releasing
// the name, so a fresh Create that reuses that name gets an uncorrupted (empty) log and raw file.
func TestEndDuringInFlightTurnDoesNotCorruptReusedLog(t *testing.T) {
	e, _ := newTestEngine(t)
	spawnStarted := make(chan struct{})
	resumeSpawn := make(chan struct{})
	e.spawn = func(_ context.Context, _ []string, _ string, _ []string, _ *sandbox.Scope, _ string) (process, error) {
		close(spawnStarted)
		<-resumeSpawn
		p := newFakeProcess()
		// The dying process still emits a terminal result the orphaned turn will try to append.
		p.emit(`{"type":"result","result":"orphan-turn","session_id":"orphan"}`)
		return p, nil
	}

	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	<-spawnStarted // runTurn is blocked inside e.spawn; the turn is in flight

	if err := e.End(snap.Name); err != nil {
		t.Fatalf("End: %v", err)
	}

	snap2, _ := e.Create(contracts.HeadlessCreateRequest{}) // reuses the just-freed name
	if snap2.Name != snap.Name {
		t.Fatalf("expected name reuse, got %q (freed %q)", snap2.Name, snap.Name)
	}
	paths := []string{filepath.Join(session.HeadlessLogDir(), snap2.Name+".log"), rawPath(snap2.Name)}

	close(resumeSpawn) // let the orphaned (ended) turn proceed — it must NOT touch snap2's files

	// The new session's files must stay empty throughout the orphan's wind-down.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		for _, p := range paths {
			if fi, err := os.Stat(p); err == nil && fi.Size() != 0 {
				t.Fatalf("orphaned ended-session turn corrupted the reused %s: %d bytes", p, fi.Size())
			}
		}
		time.Sleep(5 * time.Millisecond)
	}
	for _, p := range paths {
		fi, err := os.Stat(p)
		if err != nil {
			t.Fatalf("stat reused %s: %v", p, err)
		}
		if fi.Size() != 0 {
			t.Fatalf("reused %s = %d bytes, want 0 (uncorrupted)", p, fi.Size())
		}
	}
}

// --- reaper (injected clock) -------------------------------------------------

type testClock struct {
	mu sync.Mutex
	t  time.Time
}

func (c *testClock) now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.t
}
func (c *testClock) advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.t = c.t.Add(d)
}

func TestReaperReapsIdleAndRequestResetsClock(t *testing.T) {
	e, _ := newTestEngine(t)
	clk := &testClock{t: time.Unix(1_000_000, 0)}
	e.now = clk.now

	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	paths := []string{filepath.Join(session.HeadlessLogDir(), snap.Name+".log"), rawPath(snap.Name)}

	// A request resets the idle clock: 50m idle, request, another 50m — not yet 1h since the request.
	clk.advance(50 * time.Minute)
	e.GetSession(context.Background(), snap.Name, nil)
	clk.advance(50 * time.Minute)
	e.ReapIdle()
	if !hasSession(e, snap.Name) {
		t.Fatal("session reaped before 1h since its last request")
	}

	// ≥1h with no request → reap: entry dropped, log and raw file deleted, name released.
	clk.advance(61 * time.Minute)
	e.ReapIdle()
	if hasSession(e, snap.Name) {
		t.Fatal("idle session not reaped after ≥1h")
	}
	for _, p := range paths {
		if _, err := os.Stat(p); !os.IsNotExist(err) {
			t.Errorf("reaped %s not deleted (stat err = %v)", p, err)
		}
	}
	if _, err := e.GetSession(context.Background(), snap.Name, nil); !IsUnknownSession(err) {
		t.Errorf("reaped session still resolvable: %v", err)
	}
	snap2, _ := e.Create(contracts.HeadlessCreateRequest{})
	if snap2.Name != snap.Name {
		t.Errorf("reaped name %q not released (reallocated %q)", snap.Name, snap2.Name)
	}
}

func TestReaperSkipsBusySession(t *testing.T) {
	e, sp := newTestEngine(t)
	clk := &testClock{t: time.Unix(1_000_000, 0)}
	e.now = clk.now

	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t) // busy

	clk.advance(2 * time.Hour)
	e.ReapIdle()
	if !hasSession(e, snap.Name) {
		t.Fatal("a busy session was reaped mid-turn")
	}
	// Resolve + wind down.
	p.emit(`{"type":"result","result":"ok"}`)
	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	collect(t, ch)
}

// --- knobs + cross-kind coexistence -----------------------------------------

func TestKnobsReachSpawnedCommand(t *testing.T) {
	t.Setenv("CLAUDECODE", "1")
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{
		Agent:           ptr("code-writer"),
		Model:           ptr("sonnet"),
		ReasoningEffort: ptr("high"),
		Resume:          ptr("prior-id"),
	})
	if err := e.Send(snap.Name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	call := sp.lastCall(t)

	argv := call.argv
	assertPair := func(flag, val string) {
		for i := 0; i+1 < len(argv); i++ {
			if argv[i] == flag && argv[i+1] == val {
				return
			}
		}
		t.Errorf("argv %v missing %s %s", argv, flag, val)
	}
	assertPair("--agent", "code-writer")
	assertPair("--model", "sonnet")
	assertPair("--effort", "high")
	assertPair("--resume", "prior-id") // first turn resumes the create-supplied id

	for _, kv := range call.env {
		if len(kv) >= 11 && kv[:11] == "CLAUDECODE=" {
			t.Errorf("spawn env leaked CLAUDECODE: %q", kv)
		}
	}

	p.emit(`{"type":"result","result":"ok"}`)
	ch, _ := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	collect(t, ch)
}

// spawnEnvForTurn sends one turn on a session, captures the env handed to the spawner, then resolves
// the turn so the session returns to idle and can take another send. It returns the spawned env.
func spawnEnvForTurn(t *testing.T, e *Engine, sp *fakeSpawner, name string) []string {
	t.Helper()
	if err := e.Send(name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	env := sp.lastCall(t).env
	p.emit(`{"type":"result","result":"ok"}`)
	ch, err := e.StreamResponse(context.Background(), name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	collect(t, ch)
	return env
}

// TestPassthroughEnvReachesSpawn proves the create-supplied -e/--env vars are merged onto the spawned
// process env at spawn: a pass-through NAME that also exists in the worker's own env resolves to the
// PASS-THROUGH value and appears exactly once (a buggy append-on-top would leave the inherited entry,
// which the real child would resolve to instead), a fresh NAME lands, CLAUDECODE stays stripped — and
// the merge re-applies on the SECOND turn too (not first-turn-only, since every turn re-spawns).
func TestPassthroughEnvReachesSpawn(t *testing.T) {
	t.Setenv("CLAUDECODE", "1")
	t.Setenv("SHARED", "inherited")
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{
		Env: []string{"NEWVAR=fresh", "SHARED=passthrough"},
	})

	assertSpawnEnv := func(env []string, turn int) {
		if v, ok := envValue(env, "NEWVAR"); !ok || v != "fresh" || envCount(env, "NEWVAR") != 1 {
			t.Errorf("turn %d NEWVAR = %q (present=%v, count=%d), want fresh once", turn, v, ok, envCount(env, "NEWVAR"))
		}
		if v, ok := envValue(env, "SHARED"); !ok || v != "passthrough" || envCount(env, "SHARED") != 1 {
			t.Errorf("turn %d SHARED = %q (present=%v, count=%d), want passthrough exactly once (pass-through wins)", turn, v, ok, envCount(env, "SHARED"))
		}
		if n := envCount(env, "CLAUDECODE"); n != 0 {
			t.Errorf("turn %d CLAUDECODE present %d times, want 0", turn, n)
		}
	}

	assertSpawnEnv(spawnEnvForTurn(t, e, sp, snap.Name), 1)
	assertSpawnEnv(spawnEnvForTurn(t, e, sp, snap.Name), 2) // merge is per-turn, not cached
}

// spawnArgvForTurn sends one turn on a session, captures the argv handed to the spawner, then resolves
// the turn so the session returns to idle and can take another send. It returns the spawned argv.
func spawnArgvForTurn(t *testing.T, e *Engine, sp *fakeSpawner, name string) []string {
	t.Helper()
	if err := e.Send(name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	argv := sp.lastCall(t).argv
	p.emit(`{"type":"result","result":"ok"}`)
	ch, err := e.StreamResponse(context.Background(), name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	collect(t, ch)
	return argv
}

// TestClaudeFlagKnobsReachSpawnedCommand proves the create-supplied claude flag knobs cross both hops
// above buildArgv — request → sessionState at create, sessionState → argvOptions at spawn — and land
// in the spawned argv, on the SECOND turn as well as the first (per-turn, not first-turn-only).
func TestClaudeFlagKnobsReachSpawnedCommand(t *testing.T) {
	e, sp := newTestEngine(t)
	inline := `{"mcpServers":{}}`
	snap, _ := e.Create(contracts.HeadlessCreateRequest{
		DisableSlashCommands: true,
		StrictMcpConfig:      true,
		McpConfig:            []string{".mcp.json", inline, ".mcp.json"},
	})
	want := argvWith(
		"--disable-slash-commands",
		"--strict-mcp-config",
		"--settings", crossSessionRefusalSettings,
		"--mcp-config", ".mcp.json",
		"--mcp-config", inline,
		"--mcp-config", ".mcp.json",
	)
	assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), want)
	assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), want) // re-read every turn, not cached into turn 1
}

// TestClaudeFlagBooleansMapIndependentlyAtCreate proves each request boolean fills its OWN session
// field: set together (as the knobs-reach test sets them) a swapped fill at create is invisible.
func TestClaudeFlagBooleansMapIndependentlyAtCreate(t *testing.T) {
	for _, tc := range []struct {
		name string
		req  contracts.HeadlessCreateRequest
		want []string
	}{
		{"disable-slash-commands alone", contracts.HeadlessCreateRequest{DisableSlashCommands: true}, argvWith("--disable-slash-commands", "--settings", crossSessionRefusalSettings)},
		{"strict-mcp-config alone", contracts.HeadlessCreateRequest{StrictMcpConfig: true}, argvWith("--strict-mcp-config", "--settings", crossSessionRefusalSettings)},
		{"enable-cross-session-messaging alone", contracts.HeadlessCreateRequest{EnableCrossSessionMessaging: true}, argvWith()},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e, sp := newTestEngine(t)
			snap, _ := e.Create(tc.req)
			assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), tc.want)
		})
	}
}

// TestCrossSessionRefusalRidesEveryTurn proves the default protection is a property of the session,
// not of its first spawn: a session created with a bare request carries the refusal on turn 2 as well
// as turn 1, and one created with the opt-in carries none on either.
func TestCrossSessionRefusalRidesEveryTurn(t *testing.T) {
	for _, tc := range []struct {
		name string
		req  contracts.HeadlessCreateRequest
		want []string
	}{
		{"default refuses", contracts.HeadlessCreateRequest{}, argvWith("--settings", crossSessionRefusalSettings)},
		{"opt-in allows", contracts.HeadlessCreateRequest{EnableCrossSessionMessaging: true}, argvWith()},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e, sp := newTestEngine(t)
			snap, _ := e.Create(tc.req)
			assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), tc.want)
			assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), tc.want)
		})
	}
}

// TestPassthroughCannotReintroduceClaudeCode pins stance (b): a session created with `-e CLAUDECODE=1`
// still spawns with NO CLAUDECODE entry (the explicit pass-through is stripped, like the inherited
// one), while an unrelated pass-through in the same create still applies.
func TestPassthroughCannotReintroduceClaudeCode(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{
		Env: []string{"CLAUDECODE=1", "KEEP=yes"},
	})
	env := spawnEnvForTurn(t, e, sp, snap.Name)
	if n := envCount(env, "CLAUDECODE"); n != 0 {
		t.Errorf("CLAUDECODE present %d times, want 0 (stance (b): explicit -e CLAUDECODE is stripped)", n)
	}
	assertEnvOnce(t, env, "KEEP", "yes")
}

// TestCrossKindNamesViaEngine proves the engine allocates over the durable tmux rows through the
// shared authority: with a tmux `claude` already persisted, headless creates land on claude-2,
// claude-3 (names stay in the one space across both kinds; CT-28 dispatch side is in the session
// authority test).
func TestCrossKindNamesViaEngine(t *testing.T) {
	useStateDir(t)
	if err := session.WriteRegistry(contracts.RuntimeState{
		Sessions: []contracts.SessionEntry{{Name: "claude"}},
	}); err != nil {
		t.Fatalf("seed registry: %v", err)
	}
	auth := session.NewNameAuthority()
	e := NewEngine(testConfig(), auth)
	e.spawn = newFakeSpawner().fn

	s1, _ := e.Create(contracts.HeadlessCreateRequest{})
	s2, _ := e.Create(contracts.HeadlessCreateRequest{})
	if s1.Name != "claude-2" || s2.Name != "claude-3" {
		t.Fatalf("headless names over tmux {claude} = %q,%q, want claude-2,claude-3", s1.Name, s2.Name)
	}
	if !auth.IsHeadless("claude-2") || auth.IsHeadless("claude") {
		t.Errorf("dispatch wrong: IsHeadless(claude-2)=%v IsHeadless(claude)=%v", auth.IsHeadless("claude-2"), auth.IsHeadless("claude"))
	}
}

func TestCreateResolvesCwd(t *testing.T) {
	e, _ := newTestEngine(t)
	// Default cwd → the env's configured launch cwd (/work/proj).
	def, _ := e.Create(contracts.HeadlessCreateRequest{})
	if def.Cwd != "/work/proj" {
		t.Errorf("default cwd = %q, want /work/proj", def.Cwd)
	}
	// A /work-relative cwd is joined once; an absolute cwd is verbatim.
	rel, _ := e.Create(contracts.HeadlessCreateRequest{Cwd: ptr("App/docs")})
	if rel.Cwd != "/work/App/docs" {
		t.Errorf("relative cwd = %q, want /work/App/docs", rel.Cwd)
	}
	abs, _ := e.Create(contracts.HeadlessCreateRequest{Cwd: ptr("/home/me")})
	if abs.Cwd != "/home/me" {
		t.Errorf("absolute cwd = %q, want /home/me (verbatim)", abs.Cwd)
	}
}

// --- the status-changed poke (CT-P3) -----------------------------------------

// pokeCounter counts the payload-less status-changed signals an engine fires through its injected
// seam. A turn resolves on the engine's own goroutine, so reads go through count/waitFor rather than
// a bare field read.
type pokeCounter struct {
	mu sync.Mutex
	n  int
}

func (p *pokeCounter) fire() { p.mu.Lock(); p.n++; p.mu.Unlock() }

func (p *pokeCounter) count() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.n
}

// waitFor blocks until at least n pokes have been counted, failing the test if that never happens.
func (p *pokeCounter) waitFor(t *testing.T, n int, what string) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if p.count() >= n {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("%s: pokes = %d, want %d within 2s", what, p.count(), n)
}

// pokingEngine builds a test engine with the poke counter wired into its status-signal seam.
func pokingEngine(t *testing.T) (*Engine, *fakeSpawner, *pokeCounter) {
	t.Helper()
	e, sp := newTestEngine(t)
	c := &pokeCounter{}
	e.statusSignal = c.fire
	return e, sp, c
}

// CT-P3-04: every change to the headless session SET pokes the controller — a create, an end and an
// idle reap alike — so a headless session moves the wire on the same terms an interactive one does
// (V02). A sweep that reaps nothing pokes not at all.
func TestSessionSetChangePokes(t *testing.T) {
	e, _, c := pokingEngine(t)
	clk := &testClock{t: time.Unix(1_000_000, 0)}
	e.now = clk.now

	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if c.count() != 1 {
		t.Fatalf("pokes after Create = %d, want 1", c.count())
	}
	if err := e.End(snap.Name); err != nil {
		t.Fatalf("End: %v", err)
	}
	if c.count() != 2 {
		t.Fatalf("pokes after End = %d, want 2", c.count())
	}
	// Ending an unknown name changes nothing, so it pokes nothing.
	if err := e.End("ghost"); err != nil {
		t.Fatalf("End(unknown): %v", err)
	}
	if c.count() != 2 {
		t.Fatalf("pokes after a no-op End = %d, want 2", c.count())
	}

	if _, err := e.Create(contracts.HeadlessCreateRequest{}); err != nil {
		t.Fatalf("Create: %v", err)
	}
	e.ReapIdle() // nothing idle yet
	if c.count() != 3 {
		t.Fatalf("pokes after a sweep that reaped nothing = %d, want 3", c.count())
	}
	clk.advance(61 * time.Minute)
	e.ReapIdle()
	if c.count() != 4 {
		t.Fatalf("pokes after an idle reap = %d, want 4", c.count())
	}
}

// CT-P3-05: a turn pokes exactly TWICE — once as it is sent (its `working` moves) and once as it
// resolves, the turn boundary that moves the session's title and lastActivityAt (V04) — and the
// streamed chunks between them poke not at all (a poke per chunk would be a storm).
func TestResolvedTurnPokesOncePerTurnNotPerChunk(t *testing.T) {
	e, sp, c := pokingEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	runOneTurn(t, e, sp, snap.Name, "sess-1", "ok")
	c.waitFor(t, 3, "resolved turn")

	// The turn really did stream chunks through appendLog (init + result lines), so "one poke" is a
	// per-turn poke and not a missing one.
	ch, err := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	logs, res, _ := collect(t, ch)
	if len(logs) < 2 {
		t.Fatalf("turn produced %d log chunks, want ≥2", len(logs))
	}
	if res == nil || res.Turn != 1 {
		t.Fatalf("terminal result = %+v, want turn 1", res)
	}
	if c.count() != 3 {
		t.Fatalf("pokes for create + one turn = %d, want 3 (two per turn, none per chunk)", c.count())
	}
}

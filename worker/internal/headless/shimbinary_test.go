package headless

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// This file runs the engine against the shim BINARY: the real Engine, the real osSpawn, a real
// process, and the worker's own condenser, turn tracker and transcript reader on the other end.
// The only wiring it takes is the binary's directory on PATH — buildArgv emits a bare `claude`,
// which exec.Command resolves there — so an argv or a stream shape the shim has not been taught
// turns this red instead of being caught by no one until the gate's environments run.

var (
	shimBuildOnce sync.Once
	shimBinaryDir string
	shimBuildErr  error
)

// TestMain removes the built shim after the package's tests. The build itself is lazy, so a run
// that touches no end-to-end test builds nothing. A boxed spawn re-execs this binary as the box's
// init (sandbox.Start runs os.Executable under sandbox.InitName), which the first arm serves.
func TestMain(m *testing.M) {
	if filepath.Base(os.Args[0]) == sandbox.InitName {
		os.Exit(sandbox.RunInit(os.Args[1:], os.Stderr))
	}
	status := m.Run()
	if shimBinaryDir != "" {
		_ = os.RemoveAll(shimBinaryDir)
	}
	os.Exit(status)
}

// shimOnPath builds the shim as `claude` and puts it first on the test process's PATH — the PATH
// exec.Command resolves argv[0] against, which is the parent's own and not the spawned env. The
// suite builds it itself: the gate depends on no installed binary.
func shimOnPath(t *testing.T) {
	t.Helper()
	shimBuildOnce.Do(func() {
		dir, err := os.MkdirTemp("", "headless-claude-shim")
		if err != nil {
			shimBuildErr = err
			return
		}
		shimBinaryDir = dir
		out, err := exec.Command("go", "build", "-o", filepath.Join(dir, "claude"), "../../cmd/claude-shim").CombinedOutput()
		if err != nil {
			shimBuildErr = fmt.Errorf("building the shim: %w\n%s", err, out)
		}
	})
	if shimBuildErr != nil {
		t.Fatal(shimBuildErr)
	}
	t.Setenv("PATH", shimBinaryDir+string(os.PathListSeparator)+os.Getenv("PATH"))
}

// shimEngine is an engine whose turns really spawn the shim: NewEngine's own osSpawn is left in
// place and the binary is on PATH. HOME is a temporary directory in the test process's own
// environment, because the spawned environment is a copy of it (buildEnv) and the shim writes a
// transcript into $HOME.
func shimEngine(t *testing.T) *Engine {
	t.Helper()
	useStateDir(t)
	shimOnPath(t)
	home := t.TempDir()
	t.Setenv("HOME", home)
	cwd := t.TempDir()
	return NewEngine(&config.Config{
		WorkRoot: cwd,
		Home:     home,
		Env:      contracts.WorkerEnvConfig{Cwd: cwd},
	}, session.NewNameAuthority())
}

// sendThroughTheShim sends one prompt and streams the turn to its terminal result.
func sendThroughTheShim(t *testing.T, e *Engine, name, prompt string) ([]contracts.LogEvent, contracts.ResultEvent) {
	t.Helper()
	if err := e.Send(name, prompt, false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	ch, err := e.StreamResponse(context.Background(), name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	logs, res, incomplete := collect(t, ch)
	if incomplete != nil {
		t.Fatalf("the turn ended incomplete (status %v)", *incomplete)
	}
	if res == nil {
		t.Fatal("the turn produced no terminal result")
	}
	return logs, *res
}

func logLines(logs []contracts.LogEvent) string {
	var b strings.Builder
	for _, l := range logs {
		b.WriteString(l.Line)
		b.WriteByte('\n')
	}
	return b.String()
}

// TestShimBinaryAnswersRealTurns is the end-to-end binding: a turn's prompt crosses stdin into a
// real process, its stream-json answer comes back through the real reader, and the worker's own
// parsers derive the session id, the condensed log, the result and the title from it. The answer is
// the prompt echoed back, so a passing assertion cannot be one turn reading another's bytes. The
// second turn spawns the `--resume` argv a session that captured an id emits.
func TestShimBinaryAnswersRealTurns(t *testing.T) {
	e := shimEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	logs, res := sendThroughTheShim(t, e, snap.Name, "count the beans")
	if res.Turn != 1 {
		t.Errorf("turn = %d, want 1", res.Turn)
	}
	if res.IsError != nil {
		t.Errorf("isError = %v, want unset for a successful turn", *res.IsError)
	}
	if res.Result == nil || *res.Result != "count the beans" {
		t.Errorf("result = %v, want this turn's own prompt echoed back", res.Result)
	}
	condensed := logLines(logs)
	if !strings.Contains(condensed, "[init] Session started") || !strings.Contains(condensed, "[result] Done") {
		t.Errorf("condensed log:\n%swant the condenser's init and result lines", condensed)
	}

	after, err := e.GetSession(context.Background(), snap.Name, nil)
	if err != nil {
		t.Fatalf("GetSession: %v", err)
	}
	if after.Status == nil || *after.Status != contracts.HeadlessStatusIdle {
		t.Errorf("status after the turn = %v, want idle", after.Status)
	}
	if after.SessionId == nil || *after.SessionId == "" {
		t.Fatalf("sessionId = %v, want the id the stream reported", after.SessionId)
	}
	// The title comes off the transcript the process wrote into the test HOME — the engine's own
	// titler reading a file the shim produced, not a scripted one.
	if after.Title != "count the beans" {
		t.Errorf("title = %q, want the turn's prompt off the transcript", after.Title)
	}

	_, second := sendThroughTheShim(t, e, snap.Name, "and again")
	if second.Turn != 2 {
		t.Errorf("second turn = %d, want 2", second.Turn)
	}
	if second.Result == nil || *second.Result != "and again" {
		t.Errorf("second result = %v, want the second prompt", second.Result)
	}
	resumed, err := e.GetSession(context.Background(), snap.Name, nil)
	if err != nil {
		t.Fatalf("GetSession: %v", err)
	}
	if resumed.SessionId == nil || *resumed.SessionId != *after.SessionId {
		t.Errorf("sessionId after the resumed turn = %v, want the first turn's %q", resumed.SessionId, *after.SessionId)
	}
}

// TestShimBinaryErrorTurnLandsInErrorStatus: `!fail` replays the captured error turn, so the engine
// reads a terminal result carrying is_error off a real process and the session lands in its error
// status — the scripting requirement's own end, through the binary.
func TestShimBinaryErrorTurnLandsInErrorStatus(t *testing.T) {
	e := shimEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	logs, res := sendThroughTheShim(t, e, snap.Name, "!fail")
	if res.IsError == nil || !*res.IsError {
		t.Errorf("isError = %v, want true", res.IsError)
	}
	if res.Result == nil || *res.Result == "" {
		t.Error("the error turn reported no result text")
	}
	if condensed := logLines(logs); !strings.Contains(condensed, "[result] Failed") {
		t.Errorf("condensed log:\n%swant the condenser's failed-result line", condensed)
	}

	after, err := e.GetSession(context.Background(), snap.Name, nil)
	if err != nil {
		t.Fatalf("GetSession: %v", err)
	}
	if after.Status == nil || *after.Status != contracts.HeadlessStatusError {
		t.Errorf("status after the error turn = %v, want error", after.Status)
	}
}

// TestShimBinaryRawStream is the raw stream end to end: a real process's stdout comes back one raw
// frame per line, as the raw file holds it — the partial message carrying the answer, a prompt
// several read chunks long, whole in one frame; claude's own result line — then the worker's result.
// The prompt itself is never echoed. A reconnect at a frame's offset resumes with the next line, and
// the next turn's stream, opened at the last frame's offset, frames that turn alone.
func TestShimBinaryRawStream(t *testing.T) {
	e := shimEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	prompt := "count the beans " + strings.Repeat("b", 2*streamReadChunk)
	sendThroughTheShim(t, e, snap.Name, prompt)

	frames, end := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, 0))
	requireLines(t, "the raw stream", frameLines(frames), rawFileLines(t, e, snap.Name))
	if r := requireResult(t, end, 1); r.Result == nil || *r.Result != prompt {
		t.Errorf("the worker's result is not the echoed prompt")
	}
	firstResultAt(t, frameLines(frames))
	answered := false
	for _, f := range frames {
		obj, _ := parseObj(f.Line)
		kind := getStr(obj, "type")
		if kind == "stream_event" && getStr(getMap(getMap(obj, "event"), "delta"), "text") == prompt {
			answered = true
		}
		if strings.Contains(f.Line, prompt) && kind != "stream_event" && kind != "assistant" && kind != "result" {
			t.Errorf("the prompt reached the raw stream in a %q line", kind)
		}
	}
	if !answered {
		t.Error("no partial message carried the answer whole")
	}

	mid := len(frames) / 2
	resumed, resumedEnd := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, frames[mid].Offset))
	if !slices.Equal(resumed, frames[mid+1:]) || resumedEnd != end {
		t.Errorf("a reconnect at frame %d's offset resumed with %d frames, want the %d after it, then the same result", mid, len(resumed), len(frames)-mid-1)
	}

	sendThroughTheShim(t, e, snap.Name, "and again")
	second, end := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, frames[len(frames)-1].Offset))
	requireLines(t, "the second turn's raw stream", frameLines(second), rawFileLines(t, e, snap.Name)[len(frames):])
	if r := requireResult(t, end, 2); r.Result == nil || *r.Result != "and again" {
		t.Errorf("the second turn's result = %v, want the second prompt", r.Result)
	}
}

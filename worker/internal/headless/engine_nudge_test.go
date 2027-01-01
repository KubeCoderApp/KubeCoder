package headless

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// R1 (card #958): a task the model left running holds the send open, and after a minute of silence
// the worker nudges the model about it, once. These drive runTurn with the engine's timer seam in
// the test's hands, so which wait the engine arms, and when, is asserted rather than slept through.

// armedTimer is one wait the engine armed through its timer seam.
type armedTimer struct {
	d    time.Duration
	fire chan time.Time
}

// holdTimers hands the engine's timer seam to the test: every wait the engine arms is queued, and
// fires only when the test fires it.
func holdTimers(e *Engine) chan armedTimer {
	armed := make(chan armedTimer, 256)
	e.after = func(d time.Duration) <-chan time.Time {
		timer := armedTimer{d: d, fire: make(chan time.Time, 1)}
		armed <- timer
		return timer.fire
	}
	return armed
}

// nextTimer is the next wait the engine arms, which must be d long.
func nextTimer(t *testing.T, armed chan armedTimer, d time.Duration) armedTimer {
	t.Helper()
	select {
	case timer := <-armed:
		if timer.d != d {
			t.Fatalf("the engine armed a %s wait, want %s", timer.d, d)
		}
		return timer
	case <-time.After(2 * time.Second):
		t.Fatalf("the engine armed no %s wait within 2s", d)
		return armedTimer{}
	}
}

// startTurn creates a session and sends it one turn, returning the session's name and the turn's
// process.
func startTurn(t *testing.T, e *Engine, sp *fakeSpawner) (string, *fakeProcess) {
	t.Helper()
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if err := e.Send(snap.Name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	return snap.Name, sp.next(t)
}

// response reads the session's response stream to its terminal result.
func response(t *testing.T, e *Engine, name string) ([]contracts.LogEvent, *contracts.ResultEvent) {
	t.Helper()
	ch, err := e.StreamResponse(context.Background(), name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	logs, result, _ := collect(t, ch)
	if result == nil {
		t.Fatal("the turn resolved without a result event")
	}
	return logs, result
}

// emitAll emits lines as the process's stdout.
func emitAll(p *fakeProcess, lines []string) {
	for _, line := range lines {
		p.emit(line)
	}
}

// capturedNudge is the nudge capture.sh wrote into a nudge capture's session: the second of the two
// envelopes provenance.json records as that capture's stdin.
func capturedNudge(t *testing.T, golden string) string {
	t.Helper()
	body, err := os.ReadFile(filepath.Join("..", "claudeshim", "goldens", "provenance.json"))
	if err != nil {
		t.Fatalf("reading provenance.json: %v", err)
	}
	var provenance struct {
		Captures []struct {
			Golden string `json:"golden"`
			Stdin  string `json:"stdin"`
		} `json:"captures"`
	}
	if err := json.Unmarshal(body, &provenance); err != nil {
		t.Fatalf("parsing provenance.json: %v", err)
	}
	for _, c := range provenance.Captures {
		if c.Golden != golden {
			continue
		}
		envelopes := strings.Split(c.Stdin, "\n")
		if len(envelopes) != 2 {
			t.Fatalf("%s's stdin holds %d envelopes, want the prompt and the nudge", golden, len(envelopes))
		}
		var envelope struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
		}
		if err := json.Unmarshal([]byte(envelopes[1]), &envelope); err != nil {
			t.Fatalf("parsing %s's nudge envelope: %v", golden, err)
		}
		return envelope.Message.Content
	}
	t.Fatalf("provenance.json records no capture %s", golden)
	return ""
}

// nudgeCapture drives one nudge capture up to the nudge: its lines through the model's own result,
// then the minute of silence. It returns the lines the capture carries after the nudge was written.
func nudgeCapture(t *testing.T, armed chan armedTimer, p *fakeProcess, golden string) []string {
	t.Helper()
	lines := captureLines(t, golden)
	own := firstResultAt(t, lines)
	emitAll(p, lines[:own+1])
	nextTimer(t, armed, nudgeQuietWindow).fire <- time.Time{}
	if got, want := p.nextWrite(t), capturedNudge(t, golden); got != want {
		t.Errorf("the nudge written is\n%q\nwant the one the capture was driven with\n%q", got, want)
	}
	return lines[own+1:]
}

// V01, V05: the capture's moved Bash is left running past the model's own result, and the model
// answers the nudge by stopping it. The stopped task's notification is charged like any other and the
// nudge turn's result does not pay it, so the send ends on the quiet window after that result, with
// the model's own answer and not the nudge turn's. The condensed log shows the nudge and the task it
// named.
func TestNudgeAnsweredWithTaskStop(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	warnings := captureWarnings(t)
	name, p := startTurn(t, e, sp)

	emitAll(p, nudgeCapture(t, armed, p, claudeshim.GoldenHeadlessNudgeTaskStop))
	nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}

	logs, result := response(t, e, name)
	if result.Result == nil || *result.Result != "RETURNED" {
		t.Errorf("result = %v, want the model's own answer without the nudge turn's", result.Result)
	}
	if !strings.Contains(warnings.String(), "headless turn resolved on the delivery quiet window") {
		t.Error("the turn resolved without the quiet window's warning")
	}
	if condensed := logLines(logs); !strings.Contains(condensed, "[nudge]") || !strings.Contains(condensed, "t00000001 (Sleep 200 seconds)") {
		t.Errorf("the condensed log does not show the nudge naming t00000001:\n%s", condensed)
	}
	p.waitKilled(t)
}

// V03, V04, V05: the model answers the nudge WAITING. That reply stays out of the send's; the named
// task is never named again, so no nudge wait is armed while it runs; and the send is held until the
// kept task's delivery turn, whose text lands in the reply.
func TestNudgeAnsweredWaiting(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	warnings := captureWarnings(t)
	name, p := startTurn(t, e, sp)

	emitAll(p, nudgeCapture(t, armed, p, claudeshim.GoldenHeadlessNudgeWaiting))

	_, result := response(t, e, name)
	if result.Result == nil || *result.Result != "RETURNED\n\nNOTED" {
		t.Errorf("result = %v, want the model's own answer then the delivery turn's, without WAITING", result.Result)
	}
	if strings.Contains(warnings.String(), "quiet window") {
		t.Error("the turn resolved on the quiet window, not on the delivery turn's result")
	}
	// The waits armed after the nudge are the quiet window's between the kept task's completion and
	// its delivery turn, which opened inside it — one per line read in between, and no nudge wait.
	nextTimer(t, armed, deliveryQuietWindow)
	for len(armed) > 0 {
		if timer := <-armed; timer.d != deliveryQuietWindow {
			t.Errorf("a %s wait was armed after the nudge, want the delivery quiet window's only", timer.d)
		}
	}
	if len(p.written) != 0 {
		t.Errorf("%d more messages written after the nudge, want none", len(p.written))
	}
	p.waitKilled(t)
}

// V02: "silent" means no line at all. A running sub-agent streams task_progress, and every line
// re-arms the minute from that line on; the nudge is written only when a whole wait passes silent.
func TestNudgeWaitRestartsOnEveryLine(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)

	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"system","subtype":"task_started","task_id":"a","description":"Run alpha","task_type":"local_agent","is_backgrounded":true}`,
		`{"type":"result","result":"dispatched","session_id":"s"}`,
	})
	nextTimer(t, armed, nudgeQuietWindow)
	p.emit(`{"type":"system","subtype":"task_progress","task_id":"a","description":"working"}`)
	rearmed := nextTimer(t, armed, nudgeQuietWindow)
	if len(p.written) != 0 {
		t.Fatal("the engine nudged while the sub-agent was streaming")
	}
	rearmed.fire <- time.Time{}
	if got, want := p.nextWrite(t), nudgeMessage([]namedTask{{"a", "Run alpha"}}); got != want {
		t.Errorf("nudge = %q, want %q", got, want)
	}

	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"result","result":"WAITING","session_id":"s"}`,
		`{"type":"system","subtype":"task_notification","task_id":"a","status":"completed"}`,
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"result","result":"alpha done","session_id":"s"}`,
	})
	if _, result := response(t, e, name); result.Result == nil || *result.Result != "dispatched\n\nalpha done" {
		t.Errorf("result = %v, want the model's own answer then the delivery's", result.Result)
	}
	p.waitKilled(t)
}

// V05, never close stdin with a turn still owed: the task completes just as the nudge is written, and
// the CLI answers both in the one turn. Nothing in the stream tells that turn from a delivery's, so
// its text is kept, and the nudge's charge it left unpaid is released by the quiet window rather than
// ending the send on that turn's result.
func TestNudgeFoldedIntoADeliveryEndsOnTheQuietWindow(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	warnings := captureWarnings(t)
	name, p := startTurn(t, e, sp)

	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"system","subtype":"task_started","task_id":"a","description":"Sleep","task_type":"local_bash","is_backgrounded":true}`,
		`{"type":"result","result":"started","session_id":"s"}`,
	})
	nextTimer(t, armed, nudgeQuietWindow).fire <- time.Time{}
	p.nextWrite(t)
	emitAll(p, []string{
		`{"type":"system","subtype":"task_notification","task_id":"a","status":"completed"}`,
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"result","result":"a finished","session_id":"s"}`,
	})
	nextTimer(t, armed, deliveryQuietWindow) // armed between the completion and the turn it opened
	nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}

	if _, result := response(t, e, name); result.Result == nil || *result.Result != "started\n\na finished" {
		t.Errorf("result = %v, want the model's own answer then the folded turn's", result.Result)
	}
	if !strings.Contains(warnings.String(), "headless turn resolved on the delivery quiet window") {
		t.Error("the turn resolved without the quiet window's warning")
	}
	p.waitKilled(t)
}

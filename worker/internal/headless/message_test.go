package headless

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// Slice 245 P5: each main-thread assistant message reaches a response-stream client whole, as its
// own `event: message` frame flagged final when its text is a result's, live and on replay alike.

// streamFrom reads a session's response stream from offset to its close, every frame in order.
func streamFrom(t *testing.T, e *Engine, name string, offset int) []Event {
	t.Helper()
	ch, err := e.StreamResponse(context.Background(), name, nil, offset)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	return drainFrames(t, ch)
}

// drainFrames ranges a response stream to its close.
func drainFrames(t *testing.T, ch <-chan Event) []Event {
	t.Helper()
	var evs []Event
	done := make(chan struct{})
	go func() {
		defer close(done)
		for ev := range ch {
			evs = append(evs, ev)
		}
	}()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("stream did not close within 3s")
	}
	return evs
}

// sentMessage is what a test expects of one message frame.
type sentMessage struct {
	text  string
	final bool
}

// requireMessages checks the message frames among evs against want, in order, each carrying turn,
// and the stream ending on the result frame, so every message frame precedes it.
func requireMessages(t *testing.T, evs []Event, turn int, want []sentMessage) {
	t.Helper()
	var got []sentMessage
	for _, ev := range evs {
		if ev.Kind != EventMessage {
			continue
		}
		got = append(got, sentMessage{ev.Message.Text, ev.Message.Final})
		if ev.Message.Turn != turn {
			t.Errorf("message %q carries turn %d, want %d", ev.Message.Text, ev.Message.Turn, turn)
		}
	}
	if !slices.Equal(got, want) {
		t.Errorf("message frames =\n%+v\nwant\n%+v", got, want)
	}
	if len(evs) == 0 || evs[len(evs)-1].Kind != EventResult {
		t.Error("the stream did not end on the result frame")
	}
}

// resultTexts is every `result` event's text in a capture, in order, less the empty ones: a result
// with no text settles no message.
func resultTexts(t *testing.T, lines []string) []sentMessage {
	t.Helper()
	var texts []sentMessage
	for _, line := range lines {
		if obj, ok := parseObj(line); ok && getStr(obj, "type") == "result" && getStr(obj, "result") != "" {
			texts = append(texts, sentMessage{getStr(obj, "result"), true})
		}
	}
	return texts
}

// assistantTextAt is the index of the main-thread assistant event carrying text, failing the test
// when none does.
func assistantTextAt(t *testing.T, lines []string, text string) int {
	t.Helper()
	for i, line := range lines {
		obj, ok := parseObj(line)
		if !ok || getStr(obj, "type") != "assistant" || getStr(obj, "parent_tool_use_id") != "" {
			continue
		}
		for _, b := range getSlice(getMap(obj, "message"), "content") {
			if block, _ := b.(map[string]any); getStr(block, "type") == "text" && getStr(block, "text") == text {
				return i
			}
		}
	}
	t.Fatalf("no main-thread assistant event carries %q", text)
	return -1
}

// frameIndex is the index of the first frame match accepts, failing the test when none does.
func frameIndex(t *testing.T, evs []Event, what string, match func(Event) bool) int {
	t.Helper()
	i := slices.IndexFunc(evs, match)
	if i < 0 {
		t.Fatalf("the stream carries no %s", what)
	}
	return i
}

// V26: one send whose model answers, backgrounds a wait and answers again once it is delivered:
// both answers are framed final, each whole, in the turn they belong to.
func TestMessageFramesFlagEveryResultTextFinal(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	lines := captureLines(t, claudeshim.GoldenHeadlessTask)

	driveCapture(t, e, sp, snap.Name, lines)
	want := resultTexts(t, lines)
	if len(want) != 2 {
		t.Fatalf("the capture holds %d results, want 2", len(want))
	}
	requireMessages(t, streamFrom(t, e, snap.Name, 0), 1, want)
}

// V12, V26: four sub-agents dispatched and their deliveries. Only the main thread's messages are
// framed, one per result text — a delivery answered empty frames none — and the sub-agents' own are
// left out; the dispatching message is held past the next message until the result that trails both
// settles it, and the trailing results settle the two messages in the order they were written. A
// message whose text runs over several lines is one frame.
func TestMessageFramesWaitForATrailingResult(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	lines := captureLines(t, claudeshim.GoldenHeadlessSubagents)

	driveCapture(t, e, sp, snap.Name, lines)
	evs := streamFrom(t, e, snap.Name, 0)
	want := resultTexts(t, lines)
	if len(want) < 2 {
		t.Fatalf("the capture's results carry %d texts; the test means the dispatch's and a delivery's", len(want))
	}
	requireMessages(t, evs, 1, want)
	if last := want[len(want)-1].text; !strings.Contains(last, "\n") {
		t.Fatalf("the last delivery's text %q is one line; the test means to frame a multi-line one", last)
	}
	// The capture's shape the test means: the next message is written before the first result lands.
	if written, settled := assistantTextAt(t, lines, want[1].text), firstResultAt(t, lines); written > settled {
		t.Fatalf("the next message is written at event %d, after the first result at %d: no result trails it", written+1, settled+1)
	}

	dispatched := frameIndex(t, evs, "dispatching message's frame", func(ev Event) bool {
		return ev.Kind == EventMessage && ev.Message.Text == want[0].text
	})
	nextWritten := frameIndex(t, evs, "[text] line of the next message", func(ev Event) bool {
		return ev.Kind == EventLog && strings.Contains(ev.Log.Line, "[text] "+truncate(want[1].text, 80))
	})
	if dispatched < nextWritten {
		t.Error("the dispatching message was framed before the next message was written: its trailing result had not settled it")
	}
}

// V12, V26: a message's own tool call settles it not final, framed between its [text] line and the
// call's [tool_use] line; the text blocks of one message are framed together, once; a sub-agent's
// message is never framed.
func TestMessageFrameSettledByItsToolCall(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})

	driveCapture(t, e, sp, snap.Name, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"assistant","message":{"id":"m1","content":[{"type":"thinking","thinking":""}]}}`,
		`{"type":"assistant","message":{"id":"m1","content":[{"type":"text","text":"Let me look."}]}}`,
		`{"type":"assistant","message":{"id":"m1","content":[{"type":"tool_use","id":"tu1","name":"Bash","input":{"command":"ls"}}]}}`,
		`{"type":"assistant","parent_tool_use_id":"tu1","message":{"id":"m2","content":[{"type":"text","text":"a sub-agent's word"}]}}`,
		`{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"tu1","content":"ok"}]}}`,
		`{"type":"assistant","message":{"id":"m3","content":[{"type":"text","text":"First part. "}]}}`,
		`{"type":"assistant","message":{"id":"m3","content":[{"type":"text","text":"Second part."}]}}`,
		`{"type":"result","result":"First part. Second part.","session_id":"s"}`,
	})
	evs := streamFrom(t, e, snap.Name, 0)
	requireMessages(t, evs, 1, []sentMessage{{"Let me look.", false}, {"First part. Second part.", true}})

	text := frameIndex(t, evs, "[text] line", func(ev Event) bool {
		return ev.Kind == EventLog && strings.Contains(ev.Log.Line, "[text] Let me look.")
	})
	tool := frameIndex(t, evs, "[tool_use] line", func(ev Event) bool {
		return ev.Kind == EventLog && strings.Contains(ev.Log.Line, "[tool_use: Bash]")
	})
	if text != tool-2 || evs[tool-1].Kind != EventMessage {
		t.Errorf("the message frame is not between its [text] line (%d) and its tool call's line (%d)", text, tool)
	}
}

// V26: an interrupted turn settles the message it still holds not final, ahead of the result frame.
func TestInterruptSettlesHeldMessagesNotFinal(t *testing.T) {
	e, sp := newTestEngine(t)
	name, p := startTurn(t, e, sp)
	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"assistant","message":{"id":"m1","content":[{"type":"text","text":"Half way there."}]}}`,
	})

	// The kill closes the process's stdout behind the two buffered lines, which the turn still reads.
	if err := e.Interrupt(name); err != nil {
		t.Fatalf("Interrupt: %v", err)
	}
	p.waitKilled(t)
	evs := streamFrom(t, e, name, 0)
	requireMessages(t, evs, 1, []sentMessage{{"Half way there.", false}})
	if r := evs[len(evs)-1].Result; r.Interrupted == nil || !*r.Interrupted {
		t.Errorf("result = %+v, want interrupted", r)
	}
}

// V17: the model answers the nudge by stopping its task; the nudge's turn, its closing "Done."
// included, is left out, and the model's own answer is framed.
func TestMessageFramesLeaveOutTheNudgeTurn(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)

	emitAll(p, nudgeCapture(t, armed, p, claudeshim.GoldenHeadlessNudgeTaskStop))
	nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}

	requireMessages(t, streamFrom(t, e, name, 0), 1, []sentMessage{{"RETURNED", true}})
}

// V17: the model answers the nudge WAITING; that message is left out, and the delivery turn's
// answer is framed.
func TestMessageFramesLeaveOutWaiting(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)

	emitAll(p, nudgeCapture(t, armed, p, claudeshim.GoldenHeadlessNudgeWaiting))

	requireMessages(t, streamFrom(t, e, name, 0), 1, []sentMessage{{"RETURNED", true}, {"NOTED", true}})
}

// V17: a message of the nudge's turn settled by its own tool call stays out as well, not only the
// one its result settles.
func TestMessageFramesLeaveOutTheNudgeTurnsToolCallMessage(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)

	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"system","subtype":"task_started","task_id":"a","description":"Sleep","task_type":"local_bash","is_backgrounded":true}`,
		`{"type":"assistant","message":{"id":"m1","content":[{"type":"text","text":"started"}]}}`,
		`{"type":"result","result":"started","session_id":"s"}`,
	})
	nextTimer(t, armed, nudgeQuietWindow).fire <- time.Time{}
	p.nextWrite(t)
	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"assistant","message":{"id":"m2","content":[{"type":"text","text":"Stopping it."}]}}`,
		`{"type":"assistant","message":{"id":"m2","content":[{"type":"tool_use","id":"tu1","name":"TaskStop","input":{"task_id":"a"}}]}}`,
		`{"type":"system","subtype":"task_notification","task_id":"a","status":"stopped"}`,
		`{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"tu1","content":"stopped"}]}}`,
		`{"type":"assistant","message":{"id":"m3","content":[{"type":"text","text":"Stopped."}]}}`,
		`{"type":"result","result":"Stopped.","session_id":"s"}`,
	})
	nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}

	requireMessages(t, streamFrom(t, e, name, 0), 1, []sentMessage{{"started", true}})
}

// V17: where the stream cannot tell the nudge's turn from a delivery's — the task completes as the
// nudge is written and the CLI answers both in one turn — the turn's message is kept.
func TestMessageFramesKeepAFoldedNudgeTurn(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)

	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"system","subtype":"task_started","task_id":"a","description":"Sleep","task_type":"local_bash","is_backgrounded":true}`,
		`{"type":"assistant","message":{"id":"m1","content":[{"type":"text","text":"started"}]}}`,
		`{"type":"result","result":"started","session_id":"s"}`,
	})
	nextTimer(t, armed, nudgeQuietWindow).fire <- time.Time{}
	p.nextWrite(t)
	emitAll(p, []string{
		`{"type":"system","subtype":"task_notification","task_id":"a","status":"completed"}`,
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"assistant","message":{"id":"m2","content":[{"type":"text","text":"a finished"}]}}`,
		`{"type":"result","result":"a finished","session_id":"s"}`,
	})
	nextTimer(t, armed, deliveryQuietWindow)
	nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}

	requireMessages(t, streamFrom(t, e, name, 0), 1, []sentMessage{{"started", true}, {"a finished", true}})
}

// V12: each turn's messages carry that turn's number, the one its result frame carries; the turns
// here are the shim's own answers.
func TestMessageFramesCarryTheirTurn(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	runOneTurn(t, e, sp, snap.Name, "s", "first")
	runOneTurn(t, e, sp, snap.Name, "s", "second")

	var got []contracts.MessageEvent
	for _, ev := range streamFrom(t, e, snap.Name, 0) {
		if ev.Kind == EventMessage {
			ev.Message.Offset = 0
			got = append(got, ev.Message)
		}
	}
	want := []contracts.MessageEvent{{Text: "first", Final: true, Turn: 1}, {Text: "second", Final: true, Turn: 2}}
	if !slices.Equal(got, want) {
		t.Errorf("message frames = %+v, want %+v", got, want)
	}
}

// V12, V14: a stream opened before the turn carries the frames a replay from 0 does, and a reconnect
// at any frame's offset — a message frame's included — carries exactly the frames after it. Every
// frame's offset is the log's byte size after its line.
func TestMessageFramesReplayByOffset(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	if err := e.Send(snap.Name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	live, err := e.StreamResponse(context.Background(), snap.Name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	emitAll(p, captureLines(t, claudeshim.GoldenHeadlessTask))
	liveFrames := drainFrames(t, live)

	full := streamFrom(t, e, snap.Name, 0)
	if !slices.EqualFunc(liveFrames, full, sameFrame) {
		t.Fatalf("the live stream and the replay differ:\nlive   %+v\nreplay %+v", liveFrames, full)
	}
	size := 0
	for i, ev := range full[:len(full)-1] {
		size += len(lineOf(ev)) + 1
		if offsetOf(ev) != size {
			t.Errorf("frame %d's offset = %d, want the log's size after its line, %d", i, offsetOf(ev), size)
		}
		if resumed := streamFrom(t, e, snap.Name, offsetOf(ev)); !slices.EqualFunc(resumed, full[i+1:], sameFrame) {
			t.Errorf("a reconnect at frame %d's offset carried\n%+v\nwant\n%+v", i, resumed, full[i+1:])
		}
	}
	fi, err := os.Stat(filepath.Join(session.HeadlessLogDir(), snap.Name+".log"))
	if err != nil {
		t.Fatalf("stat log: %v", err)
	}
	if int(fi.Size()) != size {
		t.Errorf("the frames account for %d bytes, the log holds %d", size, fi.Size())
	}
}

func sameFrame(a, b Event) bool { return a == b }

// lineOf is the log line a log or message frame replays.
func lineOf(ev Event) string {
	if ev.Kind == EventMessage {
		return messageLine(messageRecord{Text: ev.Message.Text, Final: ev.Message.Final, Turn: ev.Message.Turn})
	}
	return ev.Log.Line
}

func offsetOf(ev Event) int {
	if ev.Kind == EventMessage {
		return ev.Message.Offset
	}
	return ev.Log.Offset
}

// V14: get_log reads the condensed lines alone — the log frames' lines, no message line — and its
// head and tail count those.
func TestGetLogLeavesMessageLinesOut(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	driveCapture(t, e, sp, snap.Name, captureLines(t, claudeshim.GoldenHeadlessTask))

	var condensed []string
	for _, ev := range streamFrom(t, e, snap.Name, 0) {
		if ev.Kind == EventLog {
			condensed = append(condensed, ev.Log.Line)
		}
	}
	all, err := e.GetLog(snap.Name, 0, 0)
	if err != nil {
		t.Fatalf("GetLog: %v", err)
	}
	if !slices.Equal(all.Lines, condensed) {
		t.Errorf("get_log =\n%q\nwant the log frames' lines\n%q", all.Lines, condensed)
	}
	if tail, _ := e.GetLog(snap.Name, 0, 2); !slices.Equal(tail.Lines, condensed[len(condensed)-2:]) {
		t.Errorf("tail=2 = %q, want the last two condensed lines", tail.Lines)
	}
}

// V14: a message line is one line whatever its text holds, and replays as the frame it was written
// as.
func TestMessageLineIsOneLine(t *testing.T) {
	rec := messageRecord{Text: "two\nlines\r\nand \"quotes\" <b>", Final: true, Turn: 3}
	line := messageLine(rec)
	if strings.ContainsAny(line, "\r\n") {
		t.Fatalf("message line %q spans lines", line)
	}
	ev, err := lineEvent(lineAt{text: line, offset: 99})
	if err != nil {
		t.Fatalf("lineEvent: %v", err)
	}
	want := Event{Kind: EventMessage, Message: contracts.MessageEvent{Text: rec.Text, Final: true, Turn: 3, Offset: 99}}
	if ev != want {
		t.Errorf("lineEvent = %+v, want %+v", ev, want)
	}
	if ev, _ := lineEvent(lineAt{text: "[3s] [text] hi", offset: 7}); ev.Kind != EventLog || ev.Log.Offset != 7 {
		t.Errorf("a condensed line replays as %+v, want its log frame", ev)
	}
}

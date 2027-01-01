package headless

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// A busy session takes an opted-in send into its turn in flight: the turn writes the message into
// its open stdin, marked as its user's own, and charges itself one more result for it. These replay
// the captures of a marked message entering a running `claude` turn through the spawn seam's fake,
// and drive the boundary where the turn decides it is over.

// Where capture.sh's drive.py wrote the marked message into each message capture: the number of
// stream lines it had read. The goldens do not record it.
const (
	absorbedWriteAt = 20 // inside the first Bash call, between its tool_use and its tool_result
	lateWriteAt     = 86 // inside the reply text, with no tool call left in the turn
)

// provenanceStdin is every envelope capture.sh wrote into a capture's session, in order.
func provenanceStdin(t *testing.T, golden string) []string {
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
		if c.Golden == golden {
			return strings.Split(c.Stdin, "\n")
		}
	}
	t.Fatalf("provenance.json records no capture %s", golden)
	return nil
}

// envelopeContent is the message one stdin envelope carries.
func envelopeContent(t *testing.T, envelope string) string {
	t.Helper()
	var decoded struct {
		Message struct {
			Content string `json:"content"`
		} `json:"message"`
	}
	if err := json.Unmarshal([]byte(envelope), &decoded); err != nil {
		t.Fatalf("parsing the envelope %.120s: %v", envelope, err)
	}
	return decoded.Message.Content
}

// capturedMessage is the marked message capture.sh wrote into a message capture, and its envelope
// as a stdin line.
func capturedMessage(t *testing.T, golden string) (message, envelope string) {
	t.Helper()
	stdin := provenanceStdin(t, golden)
	if len(stdin) != 2 || !strings.Contains(stdin[1], `"origin":{"kind":"human"}`) {
		t.Fatalf("%s's stdin is %q, want the prompt and the marked message", golden, stdin)
	}
	return envelopeContent(t, stdin[1]), stdin[1] + "\n"
}

// mustEnvelope is build's envelope of message.
func mustEnvelope(t *testing.T, build func(string) ([]byte, error), message string) string {
	t.Helper()
	envelope, err := build(message)
	if err != nil {
		t.Fatalf("building the envelope: %v", err)
	}
	return string(envelope)
}

// drained waits until the engine has read every line emitted into p.
func drained(t *testing.T, p *fakeProcess) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for len(p.lines) > 0 {
		if time.Now().After(deadline) {
			t.Fatalf("the engine left %d lines unread for 2s", len(p.lines))
		}
		time.Sleep(time.Millisecond)
	}
}

// rawWritten waits until the session's raw file holds size bytes: the engine is done with every
// line that adds up to it.
func rawWritten(t *testing.T, e *Engine, name string, size int64) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for {
		if _, _, got := sessionFiles(t, e, name); got == size {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("the raw file did not reach %d bytes within 2s", size)
		}
		time.Sleep(time.Millisecond)
	}
}

// bytesOf is the raw file's size once it holds lines.
func bytesOf(lines []string) int64 {
	var n int64
	for _, line := range lines {
		n += int64(len(line)) + 1
	}
	return n
}

// fireWhenDrainedOf is fireWhenDrained as a settle step.
func fireWhenDrainedOf(t *testing.T) func(chan armedTimer, *fakeProcess) {
	return func(armed chan armedTimer, p *fakeProcess) { fireWhenDrained(t, armed, p) }
}

// fireWhenDrained fires, for the rest of the test, each wait the engine has armed or arms, once the
// engine has read every line emitted into p. A wait armed with a line still unread belongs to a
// select that reads that line, so it is left unfired. Every line the turn is to read is emitted
// before this is called.
func fireWhenDrained(t *testing.T, armed chan armedTimer, p *fakeProcess) {
	done := make(chan struct{})
	t.Cleanup(func() { close(done) })
	go func() {
		for {
			select {
			case timer := <-armed:
				if len(p.lines) == 0 {
					timer.fire <- time.Time{}
				}
			case <-done:
				return
			}
		}
	}()
}

// joinAtTheDecision takes message into the session's turn under mu while the engine holds an event
// it has taken and not yet decided on: arm hands the engine that event, and returns once the engine
// has taken it. The engine needs mu to reach its decision, so the message is in the inbox when it
// does.
func joinAtTheDecision(t *testing.T, e *Engine, name, message string, arm func()) {
	t.Helper()
	e.mu.Lock()
	arm()
	joined := e.joinLocked(e.sessions[name], message)
	e.mu.Unlock()
	if !joined {
		t.Fatal("the turn refused the message before deciding it is over")
	}
}

// status is the session's status scalar.
func status(t *testing.T, e *Engine, name string) contracts.HeadlessStatus {
	t.Helper()
	snap, err := e.GetSession(context.Background(), name, nil)
	if err != nil || snap.Status == nil {
		t.Fatalf("GetSession: %v, %v", snap.Status, err)
	}
	return *snap.Status
}

// requireReceivedLine checks that the session's response stream, replayed from the start, carries the
// message written into the turn as one `[received]` log frame and never as a message frame.
func requireReceivedLine(t *testing.T, e *Engine, name, message string) {
	t.Helper()
	want := "[received] Took a message into the running turn: " + truncate(message, 80)
	logged := 0
	for _, ev := range streamFrom(t, e, name, 0) {
		switch ev.Kind {
		case EventLog:
			if strings.HasSuffix(ev.Log.Line, want) {
				logged++
			}
		case EventMessage:
			if strings.Contains(ev.Message.Text, "[received]") {
				t.Errorf("the message frame %q carries the received line", ev.Message.Text)
			}
		}
	}
	if logged != 1 {
		t.Errorf("%d log frames end on %q, want one", logged, want)
	}
}

// The envelopes a turn writes are the ones the captures were driven with: the prompt that opens the
// turn and the worker's nudge as they are today, a sender's message marked as its user's own.
func TestEnvelopesAreTheOnesTheCapturesWereDrivenWith(t *testing.T) {
	for _, golden := range []string{claudeshim.GoldenHeadlessMessageAbsorbed, claudeshim.GoldenHeadlessMessageLate} {
		stdin := provenanceStdin(t, golden)
		message, marked := capturedMessage(t, golden)
		if got, want := mustEnvelope(t, userEnvelope, envelopeContent(t, stdin[0])), stdin[0]+"\n"; got != want {
			t.Errorf("%s: the prompt's envelope is\n%s\nwant\n%s", golden, got, want)
		}
		if got := mustEnvelope(t, humanEnvelope, message); got != marked {
			t.Errorf("%s: the message's envelope is\n%s\nwant\n%s", golden, got, marked)
		}
	}
	nudge := provenanceStdin(t, claudeshim.GoldenHeadlessNudgeTaskStop)[1]
	if got := mustEnvelope(t, userEnvelope, capturedNudge(t, claudeshim.GoldenHeadlessNudgeTaskStop)); got != nudge+"\n" {
		t.Errorf("the nudge's envelope is\n%s\nwant\n%s", got, nudge)
	}
}

// A message written while the model is inside a tool call is taken into that turn: the opted-in send
// is accepted and the message written marked, a plain send is still refused, and the turn's one
// result carries the answer. Its charge is never paid, so the send ends on the quiet window.
func TestMessageTakenIntoTheRunningTurn(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	warnings := captureWarnings(t)
	name, p := startTurn(t, e, sp)
	lines := captureLines(t, claudeshim.GoldenHeadlessMessageAbsorbed)
	message, marked := capturedMessage(t, claudeshim.GoldenHeadlessMessageAbsorbed)
	if obj, _ := parseObj(lines[absorbedWriteAt-1]); getStr(obj, "type") != "rate_limit_event" {
		t.Fatalf("line %d is %.120s; the test means the first Bash call under way", absorbedWriteAt-1, lines[absorbedWriteAt-1])
	}

	emitAll(p, lines[:absorbedWriteAt])
	drained(t, p)
	if err := e.Send(name, "a plain send", false); !IsBusy(err) {
		t.Fatalf("plain Send to the busy session = %v, want ErrBusy", err)
	}
	if err := e.Send(name, message, true); err != nil {
		t.Fatalf("opted-in Send to the busy session = %v, want accepted", err)
	}
	if got := p.nextWrite(t); got != message {
		t.Fatalf("written %q, want the message", got)
	}
	if got := p.writtenEnvelopes(); !slices.Equal(got, []string{marked}) {
		t.Errorf("the envelopes written are %q, want the marked one the capture was driven with", got)
	}
	emitAll(p, lines[absorbedWriteAt:])
	nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}

	_, result := response(t, e, name)
	if result.Result == nil || *result.Result != "DONE BANANA" {
		t.Errorf("result = %v, want the turn's one answer, acting on the message", result.Result)
	}
	if !strings.Contains(warnings.String(), "headless turn resolved on the delivery quiet window") {
		t.Error("the turn resolved without the quiet window's warning")
	}
	requireReceivedLine(t, e, name, message)
	p.waitKilled(t)
}

// However many messages a turn takes in, it waits one quiet window after its last result.
func TestMessagesTakenIntoOneTurnWaitOneQuietWindow(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	warnings := captureWarnings(t)
	name, p := startTurn(t, e, sp)
	lines := captureLines(t, claudeshim.GoldenHeadlessMessageAbsorbed)
	second := slices.IndexFunc(lines, func(line string) bool {
		obj, _ := parseObj(line)
		return getStr(obj, "type") == "system" && getStr(obj, "subtype") == "task_started" && getStr(obj, "task_id") == "t00000002"
	})

	from := 0
	for i, at := range []int{absorbedWriteAt, second} {
		emitAll(p, lines[from:at])
		from = at
		drained(t, p)
		if err := e.Send(name, "message", true); err != nil {
			t.Fatalf("opted-in Send %d = %v, want accepted", i+1, err)
		}
		p.nextWrite(t)
	}
	emitAll(p, lines[second:])
	nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}

	_, result := response(t, e, name)
	if result.Result == nil || *result.Result != "DONE BANANA" {
		t.Errorf("result = %v, want the turn's one answer", result.Result)
	}
	if n := strings.Count(warnings.String(), "headless turn resolved on the delivery quiet window"); n != 1 {
		t.Errorf("the quiet window resolved the turn %d times, want once", n)
	}
	if len(armed) != 0 {
		t.Errorf("%d more waits armed after the quiet window, want none", len(armed))
	}
	p.waitKilled(t)
}

// A message written after the turn's last tool result is too late to join it: the CLI ends the turn
// on its result and runs a turn of the message's own. Stdin stays open and the process alive until
// that turn's result, whose answer joins the reply.
func TestLateMessageRunsATurnOfItsOwn(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	warnings := captureWarnings(t)
	name, p := startTurn(t, e, sp)
	lines := captureLines(t, claudeshim.GoldenHeadlessMessageLate)
	message, marked := capturedMessage(t, claudeshim.GoldenHeadlessMessageLate)
	first := firstResultAt(t, lines)
	if lateWriteAt > first {
		t.Fatalf("the write at line %d falls after the turn's result at %d", lateWriteAt, first)
	}

	emitAll(p, lines[:lateWriteAt])
	drained(t, p)
	if err := e.Send(name, message, true); err != nil {
		t.Fatalf("opted-in Send = %v, want accepted", err)
	}
	p.nextWrite(t)
	if got := p.writtenEnvelopes(); !slices.Equal(got, []string{marked}) {
		t.Errorf("the envelopes written are %q, want the marked one the capture was driven with", got)
	}
	emitAll(p, lines[lateWriteAt:first+1])
	nextTimer(t, armed, deliveryQuietWindow) // armed past the turn's result: the message's charge holds it open
	if p.stdinClosed() || status(t, e, name) != contracts.HeadlessStatusBusy {
		t.Fatal("the turn ended on its own result with the message's turn still to come")
	}
	emitAll(p, lines[first+1:])

	_, result := response(t, e, name)
	var texts []string
	for _, text := range resultTexts(t, lines) {
		texts = append(texts, text.text)
	}
	if len(texts) != 2 || !strings.Contains(texts[1], "BANANA") {
		t.Fatalf("the capture's results are %q; the test means the story and the message's answer", texts)
	}
	if want := strings.Join(texts, resultSeparator); result.Result == nil || *result.Result != want {
		t.Errorf("result = %v, want the turn's answer then the message's: %q", result.Result, want)
	}
	if strings.Contains(warnings.String(), "quiet window") {
		t.Error("the turn resolved on the quiet window, not on the message's turn's result")
	}
	requireReceivedLine(t, e, name, message)
	p.waitKilled(t)
}

// An opted-in send to an idle or an errored session starts a turn as any send does.
func TestMidTurnSendStartsATurnOnAnIdleOrErroredSession(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	for _, c := range []struct {
		prompt, result string
		want           contracts.HeadlessStatus
	}{
		{"to the idle session", `{"type":"result","result":"boom","is_error":true,"session_id":"s"}`, contracts.HeadlessStatusError},
		{"to the errored session", `{"type":"result","result":"ok","session_id":"s"}`, contracts.HeadlessStatusIdle},
	} {
		if err := e.Send(snap.Name, c.prompt, true); err != nil {
			t.Fatalf("opted-in Send %s = %v, want a turn started", c.prompt, err)
		}
		p := sp.next(t)
		if got := sp.lastCall(t).prompt; got != c.prompt {
			t.Errorf("the turn opened on %q, want the send's message %q", got, c.prompt)
		}
		p.emit(c.result)
		response(t, e, snap.Name)
		if got := status(t, e, snap.Name); got != c.want {
			t.Fatalf("status after the turn %s = %s, want %s", c.prompt, got, c.want)
		}
		if written := p.writtenEnvelopes(); len(written) != 0 {
			t.Errorf("%d messages written into the turn %s, want none", len(written), c.prompt)
		}
	}
}

// An opted-in send to a session whose turn is being interrupted is refused busy.
func TestMidTurnSendToAnInterruptingSessionIsBusy(t *testing.T) {
	e, sp := newTestEngine(t)
	sp.hold = make(chan struct{})
	name, p := startTurn(t, e, sp)
	if err := e.Interrupt(name); err != nil {
		t.Fatalf("Interrupt: %v", err)
	}
	if got := status(t, e, name); got != contracts.HeadlessStatusInterrupting {
		t.Fatalf("status = %s, want interrupting", got)
	}
	if err := e.Send(name, "joined", true); !IsBusy(err) {
		t.Fatalf("opted-in Send to the interrupting session = %v, want ErrBusy", err)
	}
	close(sp.hold)
	if _, result := response(t, e, name); result.Interrupted == nil || !*result.Interrupted {
		t.Errorf("result = %+v, want interrupted", result)
	}
	if written := p.writtenEnvelopes(); len(written) != 0 {
		t.Errorf("%d messages written into the interrupted turn, want none", len(written))
	}
}

// A message taken in after the engine read the turn's terminal result, and before it decided on it,
// is counted in the decision: the turn writes it and goes on to the message's own turn.
func TestMessageTakenInAtTheTerminalResultIsCounted(t *testing.T) {
	e, sp := newTestEngine(t)
	holdTimers(e)
	name, p := startTurn(t, e, sp)
	opening := []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"assistant","message":{"id":"m1","content":[{"type":"text","text":"done"}]}}`,
	}
	emitAll(p, opening)
	rawWritten(t, e, name, bytesOf(opening))

	joinAtTheDecision(t, e, name, "late", func() {
		p.emit(`{"type":"result","result":"done","session_id":"s"}`)
		drained(t, p)
	})
	if got := p.nextWrite(t); got != "late" {
		t.Fatalf("written %q, want the message taken in", got)
	}
	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"result","result":"late answer","session_id":"s"}`,
	})
	if _, result := response(t, e, name); result.Result == nil || *result.Result != "done\n\nlate answer" {
		t.Errorf("result = %v, want the turn's answer then the message's", result.Result)
	}
	p.waitKilled(t)
}

// A message taken in after the quiet window fired, and before the engine decided on it, is counted
// in the decision: the turn writes it and goes on to the message's own turn.
func TestMessageTakenInAtTheQuietWindowIsCounted(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)
	p.emit(`{"type":"system","subtype":"init","session_id":"s"}`)
	drained(t, p)
	if err := e.Send(name, "absorbed", true); err != nil {
		t.Fatalf("opted-in Send = %v, want accepted", err)
	}
	p.nextWrite(t)
	p.emit(`{"type":"result","result":"done","session_id":"s"}`)
	window := nextTimer(t, armed, deliveryQuietWindow)

	joinAtTheDecision(t, e, name, "late", func() {
		window.fire <- time.Time{}
		deadline := time.Now().Add(2 * time.Second)
		for len(window.fire) > 0 {
			if time.Now().After(deadline) {
				t.Fatal("the engine did not take the fired window within 2s")
			}
			time.Sleep(time.Millisecond)
		}
	})
	if got := p.nextWrite(t); got != "late" {
		t.Fatalf("written %q, want the message taken in", got)
	}
	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"result","result":"late answer","session_id":"s"}`,
	})
	fireWhenDrained(t, armed, p)
	if _, result := response(t, e, name); result.Result == nil || *result.Result != "done\n\nlate answer" {
		t.Errorf("result = %v, want the turn's answer then the message's", result.Result)
	}
	p.waitKilled(t)
}

// Once the turn has decided it is over, an opted-in send that lands while the worker closes stdin
// and ends the process is refused busy, whichever way the turn ended, and nothing is written.
func TestMidTurnSendAfterTheTurnIsOverIsBusy(t *testing.T) {
	for _, c := range []struct {
		name string
		// end drives the turn to its end, parking the engine at the hook it sets, and returns how many
		// messages it wrote into the turn.
		end func(t *testing.T, e *Engine, name string, p *fakeProcess, armed chan armedTimer, park func()) int
	}{
		{"terminal result", func(t *testing.T, _ *Engine, _ string, p *fakeProcess, _ chan armedTimer, park func()) int {
			p.setHook(&p.onCloseStdin, park)
			emitAll(p, []string{
				`{"type":"system","subtype":"init","session_id":"s"}`,
				`{"type":"result","result":"done","session_id":"s"}`,
			})
			return 0
		}},
		{"quiet window", func(t *testing.T, e *Engine, name string, p *fakeProcess, armed chan armedTimer, park func()) int {
			p.setHook(&p.onCloseStdin, park)
			p.emit(`{"type":"system","subtype":"init","session_id":"s"}`)
			drained(t, p)
			if err := e.Send(name, "absorbed", true); err != nil {
				t.Fatalf("opted-in Send = %v, want accepted", err)
			}
			p.nextWrite(t)
			p.emit(`{"type":"result","result":"done","session_id":"s"}`)
			nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}
			return 1
		}},
		{"EOF", func(t *testing.T, _ *Engine, _ string, p *fakeProcess, _ chan armedTimer, park func()) int {
			var once sync.Once
			p.setHook(&p.onKill, func() { once.Do(park) })
			p.emit(`{"type":"system","subtype":"init","session_id":"s"}`)
			p.closeLines()
			return 0
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			e, sp := newTestEngine(t)
			armed := holdTimers(e)
			name, p := startTurn(t, e, sp)
			parked, release := make(chan struct{}), make(chan struct{})
			written := c.end(t, e, name, p, armed, func() {
				close(parked)
				<-release
			})
			select {
			case <-parked:
			case <-time.After(2 * time.Second):
				t.Fatal("the turn did not reach its end within 2s")
			}
			if err := e.Send(name, "too late", true); !IsBusy(err) {
				t.Errorf("opted-in Send after the decision = %v, want ErrBusy", err)
			}
			if got := status(t, e, name); got != contracts.HeadlessStatusBusy {
				t.Errorf("status while the turn ends = %s, want busy", got)
			}
			close(release)
			response(t, e, name)
			if got := len(p.writtenEnvelopes()); got != written {
				t.Errorf("%d messages written into the turn, want %d", got, written)
			}
		})
	}
}

// raceRounds is how many times each race is run.
const raceRounds = 64

// An opted-in send raced against each way a turn ends is either taken in before the turn decides it
// is over, and counted in that decision, or refused busy: never accepted for a message the worker
// then loses. The engine's end is held until the send has returned, so the send never lands on the
// idle session after the turn.
func TestMidTurnSendRacesTheTurnsEnd(t *testing.T) {
	for _, c := range []struct {
		name string
		// setup brings the turn to the edge of its end and returns the event that ends it.
		setup func(t *testing.T, e *Engine, name string, p *fakeProcess, armed chan armedTimer) (end func())
		// joined checks the turn after the message was accepted, refused the turn after it was not.
		joined, refused func(t *testing.T, e *Engine, p *fakeProcess, armed chan armedTimer, name string)
	}{
		{
			name: "terminal result",
			setup: func(t *testing.T, _ *Engine, _ string, p *fakeProcess, _ chan armedTimer) func() {
				p.emit(`{"type":"system","subtype":"init","session_id":"s"}`)
				return func() { p.emit(`{"type":"result","result":"done","session_id":"s"}`) }
			},
			joined: func(t *testing.T, e *Engine, p *fakeProcess, armed chan armedTimer, name string) {
				lateTurn(t, e, p, armed, name)
			},
			refused: func(t *testing.T, e *Engine, p *fakeProcess, _ chan armedTimer, name string) {
				requireReply(t, e, name, "done", 0, p)
			},
		},
		{
			name: "quiet window",
			setup: func(t *testing.T, e *Engine, name string, p *fakeProcess, armed chan armedTimer) func() {
				p.emit(`{"type":"system","subtype":"init","session_id":"s"}`)
				drained(t, p)
				if err := e.Send(name, "absorbed", true); err != nil {
					t.Fatalf("opted-in Send = %v, want accepted", err)
				}
				p.nextWrite(t)
				p.emit(`{"type":"result","result":"done","session_id":"s"}`)
				window := nextTimer(t, armed, deliveryQuietWindow)
				return func() { window.fire <- time.Time{} }
			},
			joined: func(t *testing.T, e *Engine, p *fakeProcess, armed chan armedTimer, name string) {
				lateTurn(t, e, p, armed, name)
			},
			refused: func(t *testing.T, e *Engine, p *fakeProcess, _ chan armedTimer, name string) {
				requireReply(t, e, name, "done", 1, p)
			},
		},
		{
			// An accepted message is written or not before the process's exit is read; the turn ends in
			// the error its own result reports either way.
			name: "EOF",
			setup: func(t *testing.T, _ *Engine, _ string, p *fakeProcess, _ chan armedTimer) func() {
				p.emit(`{"type":"system","subtype":"init","session_id":"s"}`)
				return p.closeLines
			},
			joined: func(t *testing.T, e *Engine, p *fakeProcess, _ chan armedTimer, name string) {
				requireErrored(t, e, name)
			},
			refused: func(t *testing.T, e *Engine, p *fakeProcess, _ chan armedTimer, name string) {
				requireErrored(t, e, name)
				if written := p.writtenEnvelopes(); len(written) != 0 {
					t.Errorf("%d messages written into the turn, want none", len(written))
				}
			},
		},
	} {
		t.Run(c.name, func(t *testing.T) {
			var joined, refused int
			for range raceRounds {
				e, sp := newTestEngine(t)
				armed := holdTimers(e)
				name, p := startTurn(t, e, sp)
				end := c.setup(t, e, name, p, armed)
				sent := make(chan struct{})
				p.setHook(&p.onCloseStdin, func() { <-sent })
				p.setHook(&p.onKill, func() { <-sent })

				var err error
				var wg sync.WaitGroup
				wg.Add(2)
				go func() {
					defer wg.Done()
					end()
				}()
				go func() {
					defer wg.Done()
					defer close(sent)
					err = e.Send(name, "joined", true)
				}()
				wg.Wait()

				switch {
				case err == nil:
					joined++
					c.joined(t, e, p, armed, name)
				case IsBusy(err):
					refused++
					c.refused(t, e, p, armed, name)
				default:
					t.Fatalf("opted-in Send = %v, want accepted or ErrBusy", err)
				}
				p.waitKilled(t)
				if len(sp.procs) != 0 {
					t.Fatal("the send started a turn of its own")
				}
			}
			t.Logf("%d sends taken in, %d refused", joined, refused)
		})
	}
}

// lateTurn checks a message accepted as the turn ended: it is written, and the turn is still open
// to collect the message's own turn, whose answer joins the reply.
func lateTurn(t *testing.T, e *Engine, p *fakeProcess, armed chan armedTimer, name string) {
	t.Helper()
	if got := p.nextWrite(t); got != "joined" {
		t.Fatalf("written %q, want the accepted message", got)
	}
	emitAll(p, []string{
		`{"type":"system","subtype":"init","session_id":"s"}`,
		`{"type":"result","result":"late answer","session_id":"s"}`,
	})
	fireWhenDrained(t, armed, p)
	if _, result := response(t, e, name); result.Result == nil || *result.Result != "done\n\nlate answer" {
		t.Errorf("result = %v, want the turn's answer then the accepted message's", result.Result)
	}
}

// requireReply checks a turn that ended without the refused message: its reply, and the messages
// written into it.
func requireReply(t *testing.T, e *Engine, name, reply string, written int, p *fakeProcess) {
	t.Helper()
	if _, result := response(t, e, name); result.Result == nil || *result.Result != reply {
		t.Errorf("result = %v, want %q", result.Result, reply)
	}
	if got := len(p.writtenEnvelopes()); got != written {
		t.Errorf("%d messages written into the turn, want %d", got, written)
	}
}

// requireErrored checks a turn that ended on its process's exit.
func requireErrored(t *testing.T, e *Engine, name string) {
	t.Helper()
	if _, result := response(t, e, name); result.IsError == nil || !*result.IsError {
		t.Errorf("result = %+v, want the error the exit reports", result)
	}
}

// nudgeTurnMessage drives a nudge capture up to the nudge, writes a message once the engine has
// read the first at lines of what follows it, and plays the rest. It returns the capture, what
// follows the nudge, and the session.
func nudgeTurnMessage(t *testing.T, golden string, at func(rest []string) int, settle func(chan armedTimer, *fakeProcess)) (e *Engine, name string, p *fakeProcess, lines, rest []string) {
	t.Helper()
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p = startTurn(t, e, sp)
	lines = captureLines(t, golden)
	rest = nudgeCapture(t, armed, p, golden)
	k := at(rest)
	emitAll(p, rest[:k])
	drained(t, p)
	if err := e.Send(name, "message", true); err != nil {
		t.Fatalf("opted-in Send into the nudge's turn = %v, want accepted", err)
	}
	p.nextWrite(t)
	written := p.writtenEnvelopes()
	if len(written) != 2 || written[0] != mustEnvelope(t, userEnvelope, capturedNudge(t, golden)) || written[1] != mustEnvelope(t, humanEnvelope, "message") {
		t.Fatalf("the envelopes written are %q, want the nudge as it is written today, then the marked message", written)
	}
	emitAll(p, rest[k:])
	settle(armed, p)
	return e, name, p, lines, rest
}

// toolCallAt is the index of the main-thread assistant event calling tool.
func toolCallAt(t *testing.T, lines []string, tool string) int {
	t.Helper()
	for i, line := range lines {
		obj, _ := parseObj(line)
		if getStr(obj, "type") != "assistant" || getStr(obj, "parent_tool_use_id") != "" {
			continue
		}
		for _, b := range getSlice(getMap(obj, "message"), "content") {
			if block, _ := b.(map[string]any); getStr(block, "type") == "tool_use" && getStr(block, "name") == tool {
				return i
			}
		}
	}
	t.Fatalf("no main-thread assistant event calls %s", tool)
	return -1
}

// requireNudgeTurnKept checks a send whose nudge turn took a message in: what the turn emitted from
// the write on is kept in the reply, the message frames and the raw file, and no raw frame is tagged.
func requireNudgeTurnKept(t *testing.T, e *Engine, name string, lines, raw []string, reply string, frames []sentMessage) {
	t.Helper()
	evs := streamFrom(t, e, name, 0)
	if result := evs[len(evs)-1]; result.Kind != EventResult || result.Result.Result == nil || *result.Result.Result != reply {
		t.Errorf("the stream ends on %+v, want the result %q", result, reply)
	}
	requireMessages(t, evs, 1, frames)
	requireLines(t, "the raw file", rawFileLines(t, e, name), raw)
	rawFrames, _ := rawFramesOf(t, rawStreamFrom(t, e, name, 0))
	if tagged := taggedFrames(rawFrames); len(tagged) != 0 {
		t.Errorf("%d raw frames are tagged nudge, want none: %+v", len(tagged), tagged)
	}
}

// A message written into the nudge's turn while it is under way — as the model stops the task —
// stops that turn being the nudge's from the write on: its answer joins the reply and reaches the
// message frames, its lines from the write on stay in the raw file, and its result is untagged.
// What it emitted before the write stays the nudge's.
func TestMessageWrittenIntoTheNudgesTurnKeepsItsAnswer(t *testing.T) {
	golden := claudeshim.GoldenHeadlessNudgeTaskStop
	var k int
	e, name, p, lines, rest := nudgeTurnMessage(t, golden, func(rest []string) int {
		k = toolCallAt(t, rest, "TaskStop")
		return k
	}, func(armed chan armedTimer, _ *fakeProcess) {
		nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}
	})
	own := len(lines) - len(rest) - 1
	_, through := nudgeTurnSpan(t, rest)
	nudgeAnswer, _ := parseObj(rest[through])

	requireNudgeTurnKept(t, e, name, lines,
		slices.Concat(lines[:own+1], taskNoticeLines(rest[:k]), rest[k:]),
		"RETURNED\n\n"+getStr(nudgeAnswer, "result"),
		resultTexts(t, lines))
	p.waitKilled(t)
}

// A message written after the nudge, before the nudge's turn opens, leaves its charge outstanding
// at that opener, so the turn is never taken for the nudge's own: all of it is kept.
func TestTurnOpenedWithAMessageOwedIsNotTheNudges(t *testing.T) {
	golden := claudeshim.GoldenHeadlessNudgeTaskStop
	e, name, p, lines, rest := nudgeTurnMessage(t, golden, func([]string) int { return 0 }, func(armed chan armedTimer, _ *fakeProcess) {
		nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}
	})
	_, through := nudgeTurnSpan(t, rest)
	nudgeAnswer, _ := parseObj(rest[through])

	requireNudgeTurnKept(t, e, name, lines, lines, "RETURNED\n\n"+getStr(nudgeAnswer, "result"), resultTexts(t, lines))
	p.waitKilled(t)
}

// A message written into the nudge's turn the model answers WAITING: WAITING stays the nudge's
// answer, out of the reply and the message frames, and the kept task's delivery still lands.
func TestWaitingStaysTheNudgesAnswerAfterAMessage(t *testing.T) {
	golden := claudeshim.GoldenHeadlessNudgeWaiting
	e, name, p, lines, rest := nudgeTurnMessage(t, golden, func([]string) int { return 1 }, fireWhenDrainedOf(t))
	own := len(lines) - len(rest) - 1

	requireNudgeTurnKept(t, e, name, lines, slices.Concat(lines[:own+1], rest[1:]), "RETURNED\n\nNOTED",
		[]sentMessage{{"RETURNED", true}, {"NOTED", true}})
	p.waitKilled(t)
}

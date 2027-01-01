package headless

import (
	"context"
	"reflect"
	"slices"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// Every headless turn runs with `--include-partial-messages` (buildArgv), so stdout carries a
// `stream_event` line per partial message beside the events the condensed log and the message lines
// are built from. These drive the committed captures taken with the flag on through the engine twice
// — as captured, and with the `stream_event` lines taken out — and hold the default stream to
// coming out the same both times.

// withoutPartialMessages is a capture's lines less its `stream_event` ones.
func withoutPartialMessages(lines []string) []string {
	return slices.DeleteFunc(slices.Clone(lines), func(line string) bool {
		event, ok := parseObj(line)
		return ok && getStr(event, "type") == "stream_event"
	})
}

// defaultOutcome is what one turn shows a reader of the default stream, and what it made the
// engine do: every frame the response stream replays from offset 0 — the log lines, the message
// frames with their `final`, the worker's result — each message written into the turn's stdin, and
// the length of every wait the engine armed, in order.
type defaultOutcome struct {
	frames  []Event
	written []string
	waits   []time.Duration
}

// driveDefault runs one turn over lines through a fresh engine on a fixed clock. A nudged turn is
// nudged where capture.sh wrote the nudge: once the model's own result has left a task running and
// the engine has armed its nudge wait. Every other wait is fired only once the engine has read every
// line, so no fired wait races a line still to be read; a wait whose select already took a line is
// left behind, and firing it reaches nothing.
func driveDefault(t *testing.T, lines []string, nudged bool) defaultOutcome {
	t.Helper()
	e, sp := newTestEngine(t)
	clock := time.Date(2026, 10, 18, 12, 0, 0, 0, time.UTC)
	e.now = func() time.Time { return clock }
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)

	var out defaultOutcome
	rest := lines
	if nudged {
		own := firstResultAt(t, lines)
		emitAll(p, lines[:own+1])
		timer := nextTimer(t, armed, nudgeQuietWindow)
		out.waits = append(out.waits, timer.d)
		timer.fire <- time.Time{}
		out.written = append(out.written, p.nextWrite(t))
		rest = lines[own+1:]
	}
	emitAll(p, rest)
	for deadline := time.Now().Add(3 * time.Second); len(p.lines) > 0; time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the engine did not read every line within 3s")
		}
	}

	resolved := make(chan struct{})
	go func() {
		defer close(resolved)
		ch, err := e.StreamResponse(context.Background(), name, nil, 0)
		if err != nil {
			t.Errorf("StreamResponse: %v", err)
			return
		}
		for range ch {
		}
	}()
	for done := false; !done; {
		select {
		case timer := <-armed:
			out.waits = append(out.waits, timer.d)
			timer.fire <- time.Time{}
		case <-resolved:
			done = true
		case <-time.After(3 * time.Second):
			t.Fatal("the turn did not resolve within 3s")
		}
	}
	for len(armed) > 0 {
		out.waits = append(out.waits, (<-armed).d)
	}
	for len(p.written) > 0 {
		out.written = append(out.written, <-p.written)
	}
	out.frames = streamFrom(t, e, name, 0)
	return out
}

// TestDefaultStreamUnchangedByPartialMessages: over each capture that carries partial messages, the
// default stream and the engine's handling of the turn are the ones the same capture produces
// with its `stream_event` lines taken out — the condensed log lines and their offsets, the message
// frames and their `final`, the worker's result text, and the nudge: when it is written, what it
// says, and the waits around it. The sub-agent capture's own sub-agents print between the main
// thread's messages; the nudge captures hold the nudge's turn the message lines leave out.
func TestDefaultStreamUnchangedByPartialMessages(t *testing.T) {
	captures := []struct {
		name   string
		nudged bool
	}{
		{claudeshim.GoldenHeadlessSuccess, false},
		{claudeshim.GoldenHeadlessTask, false},
		{claudeshim.GoldenHeadlessSubagents, false},
		{claudeshim.GoldenHeadlessNudgeTaskStop, true},
		{claudeshim.GoldenHeadlessNudgeWaiting, true},
	}
	for _, c := range captures {
		t.Run(c.name, func(t *testing.T) {
			lines := captureLines(t, c.name)
			stripped := withoutPartialMessages(lines)
			if len(stripped) == len(lines) {
				t.Fatalf("%s carries no stream_event line: it was not captured with partial messages on", c.name)
			}

			with := driveDefault(t, lines, c.nudged)
			without := driveDefault(t, stripped, c.nudged)
			if !reflect.DeepEqual(with, without) {
				t.Errorf("with partial messages:\n%s\nwithout:\n%s", describeOutcome(with), describeOutcome(without))
			}
			if len(with.frames) == 0 || with.frames[len(with.frames)-1].Kind != EventResult {
				t.Fatal("the stream did not end on the result frame")
			}
			if c.nudged && (len(with.written) == 0 || with.written[0] != capturedNudge(t, c.name)) {
				t.Errorf("the nudge written is %q, want the one the capture was driven with", with.written)
			}
		})
	}
}

// describeOutcome renders an outcome one frame per line, for a failure message.
func describeOutcome(o defaultOutcome) string {
	var b []byte
	for _, ev := range o.frames {
		switch ev.Kind {
		case EventLog:
			b = append(b, "log      "+ev.Log.Line+"\n"...)
		case EventMessage:
			b = append(b, "message  "+ev.Message.Text+finalMark(ev.Message)+"\n"...)
		case EventResult:
			b = append(b, "result   "+resultMark(ev.Result)+"\n"...)
		}
	}
	for _, w := range o.written {
		b = append(b, "written  "+w+"\n"...)
	}
	for _, d := range o.waits {
		b = append(b, "wait     "+d.String()+"\n"...)
	}
	return string(b)
}

func finalMark(m contracts.MessageEvent) string {
	if m.Final {
		return " (final)"
	}
	return ""
}

func resultMark(r contracts.ResultEvent) string {
	if r.Result == nil {
		return "<no text>"
	}
	return *r.Result
}

package headless

import (
	"context"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/claudeshim"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// Slice 247 P3: the raw response stream replays the session's raw file from a raw-file offset — one
// raw frame per line, carrying the raw-file byte offset after it — follows the turn live, and ends on
// the worker's own result frame, or on the incomplete marker at a bounded waitMs.

// rawStreamFrom reads a session's raw response stream from offset to its close, every frame in order.
func rawStreamFrom(t *testing.T, e *Engine, name string, offset int) []Event {
	t.Helper()
	ch, err := e.StreamRawResponse(context.Background(), name, nil, offset)
	if err != nil {
		t.Fatalf("StreamRawResponse: %v", err)
	}
	return drainFrames(t, ch)
}

// rawFramesOf is a raw stream's raw frames and the frame that ends it, failing the test unless every
// frame before the last is a raw frame.
func rawFramesOf(t *testing.T, evs []Event) ([]RawFrame, Event) {
	t.Helper()
	if len(evs) == 0 {
		t.Fatal("the raw stream closed without a frame")
	}
	var frames []RawFrame
	for _, ev := range evs[:len(evs)-1] {
		if ev.Kind != EventRaw {
			t.Fatalf("a %s frame before the stream's end, want raw frames only", ev.Kind)
		}
		frames = append(frames, ev.Raw)
	}
	return frames, evs[len(evs)-1]
}

// frameLines is the raw frames' lines, in order.
func frameLines(frames []RawFrame) []string {
	lines := make([]string, len(frames))
	for i, f := range frames {
		lines[i] = f.Line
	}
	return lines
}

// requireResult fails the test unless ev is the worker's result frame for turn.
func requireResult(t *testing.T, ev Event, turn int) contracts.ResultEvent {
	t.Helper()
	if ev.Kind != EventResult {
		t.Fatalf("the stream ends on a %s frame, want the result", ev.Kind)
	}
	if ev.Result.Turn != turn {
		t.Errorf("the result frame is turn %d's, want turn %d's", ev.Result.Turn, turn)
	}
	return ev.Result
}

// A finished turn replays as the raw file's lines — partial messages and claude's own result line
// among them — each with the raw-file offset after it, then the worker's result, the one the
// condensed stream ends on. A later turn appends: from 0 the stream replays both, and from the first
// turn's last offset the second alone.
func TestRawStreamReplaysTheRawFileThenTheResult(t *testing.T) {
	captured := captureLines(t, claudeshim.GoldenHeadlessSuccess)
	turnLines := slices.Concat(captured, []string{"", "not stream-json"})
	e, _ := newTestEngine(t)
	bufferedSpawn(e, turnLines)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	sendAndResolve(t, e, snap.Name)

	frames, end := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, 0))
	requireLines(t, "the raw stream", frameLines(frames), rawFileLines(t, e, snap.Name))
	requireLines(t, "the raw stream", frameLines(frames), turnLines)
	offset := 0
	for _, f := range frames {
		offset += len(f.Line) + 1
		if f.Offset != offset {
			t.Fatalf("frame %.80q carries offset %d, want %d (the raw file's bytes through it)", f.Line, f.Offset, offset)
		}
	}
	if _, _, rawSize := sessionFiles(t, e, snap.Name); int64(offset) != rawSize {
		t.Errorf("the last frame's offset is %d, the raw file %d bytes", offset, rawSize)
	}
	if len(withoutPartialMessages(frameLines(frames))) == len(frames) {
		t.Error("no partial message reached the raw stream")
	}
	firstResultAt(t, frameLines(frames)) // claude's own result line is framed
	condensed := streamFrom(t, e, snap.Name, 0)
	if got, want := requireResult(t, end, 1), condensed[len(condensed)-1].Result; got.Result == nil || want.Result == nil || *got.Result != *want.Result {
		t.Errorf("the raw stream's result is %+v, want the condensed stream's %+v", got, want)
	}

	first := frames[len(frames)-1].Offset
	sendAndResolve(t, e, snap.Name)
	all, end := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, 0))
	requireLines(t, "the raw stream of both turns", frameLines(all), slices.Concat(turnLines, turnLines))
	requireResult(t, end, 2)
	second, end := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, first))
	requireLines(t, "the raw stream from the first turn's end", frameLines(second), turnLines)
	requireResult(t, end, 2)
}

// A reconnect at any frame's offset resumes with the very next line and ends on the same result.
func TestRawStreamReconnectResumesAtAFramesOffset(t *testing.T) {
	e, _ := newTestEngine(t)
	bufferedSpawn(e, captureLines(t, claudeshim.GoldenHeadlessSuccess))
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	sendAndResolve(t, e, snap.Name)

	full, end := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, 0))
	for i, f := range full {
		resumed, resumedEnd := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, f.Offset))
		if !slices.Equal(resumed, full[i+1:]) {
			t.Fatalf("a reconnect at frame %d's offset %d resumed with %d frames, want the %d after it", i, f.Offset, len(resumed), len(full)-i-1)
		}
		if resumedEnd != end {
			t.Fatalf("a reconnect at frame %d's offset ended on %+v, want %+v", i, resumedEnd, end)
		}
	}
}

// nextEvent is the stream's next frame.
func nextEvent(t *testing.T, ch <-chan Event) Event {
	t.Helper()
	select {
	case ev, ok := <-ch:
		if !ok {
			t.Fatal("the stream closed")
		}
		return ev
	case <-time.After(3 * time.Second):
		t.Fatal("no frame within 3s")
		return Event{}
	}
}

// A stream opened before the turn prints anything frames each line as the process prints it, then
// the result.
func TestRawStreamFollowsTheTurnLive(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if err := e.Send(snap.Name, "go"); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	ch, err := e.StreamRawResponse(context.Background(), snap.Name, nil, 0)
	if err != nil {
		t.Fatalf("StreamRawResponse: %v", err)
	}
	for _, line := range captureLines(t, claudeshim.GoldenHeadlessSuccess) {
		p.emit(line)
		if ev := nextEvent(t, ch); ev.Kind != EventRaw || ev.Raw.Line != line {
			t.Fatalf("after %.80q the stream framed %+v, want that line", line, ev)
		}
	}
	requireResult(t, nextEvent(t, ch), 1)
	if ev, open := <-ch; open {
		t.Fatalf("a frame after the result: %+v", ev)
	}
}

// A bounded raw stream frames what the turn has printed, then ends on the incomplete marker carrying
// the session's status.
func TestRawStreamBoundedIncomplete(t *testing.T) {
	e, sp := newTestEngine(t)
	fire := make(chan time.Time, 1)
	e.after = func(time.Duration) <-chan time.Time { return fire }
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if err := e.Send(snap.Name, "go"); err != nil {
		t.Fatalf("Send: %v", err)
	}
	init := `{"type":"system","subtype":"init","session_id":"s"}`
	sp.next(t).emit(init)

	wm := 50
	ch, err := e.StreamRawResponse(context.Background(), snap.Name, &wm, 0)
	if err != nil {
		t.Fatalf("StreamRawResponse: %v", err)
	}
	if ev := nextEvent(t, ch); ev.Kind != EventRaw || ev.Raw.Line != init || ev.Raw.Offset != len(init)+1 {
		t.Fatalf("first frame = %+v, want the init line", ev)
	}
	fire <- time.Unix(0, 0)
	if ev := nextEvent(t, ch); ev.Kind != EventIncomplete || ev.Status != contracts.HeadlessStatusBusy {
		t.Fatalf("the bound framed %+v, want incomplete busy", ev)
	}
	_ = e.End(snap.Name)
}

// The worker's exchange with the session stays out of the raw stream: neither the nudge it writes
// nor the condensed log's [nudge] line, nor the main thread's lines of the nudge's turn, reach it —
// it frames the raw file, whose nudge-turn rule P2 pins — and the worker's result still ends it,
// after a kept task notice where the nudge's turn stopped a task.
func TestRawStreamLeavesOutTheNudgeExchange(t *testing.T) {
	for _, c := range []struct {
		golden string
		settle func(t *testing.T, armed chan armedTimer)
		before string
	}{
		{claudeshim.GoldenHeadlessNudgeWaiting, func(*testing.T, chan armedTimer) {}, "result"},
		{claudeshim.GoldenHeadlessNudgeTaskStop, func(t *testing.T, armed chan armedTimer) {
			nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}
		}, "system"},
	} {
		t.Run(c.golden, func(t *testing.T) {
			e, sp := newTestEngine(t)
			armed := holdTimers(e)
			name, p := startTurn(t, e, sp)
			rest := nudgeCapture(t, armed, p, c.golden)
			emitAll(p, rest)
			c.settle(t, armed)
			response(t, e, name)

			frames, end := rawFramesOf(t, rawStreamFrom(t, e, name, 0))
			requireLines(t, "the raw stream", frameLines(frames), rawFileLines(t, e, name))
			if len(frames) >= len(captureLines(t, c.golden)) {
				t.Errorf("the raw stream holds %d of the capture's %d lines, want the nudge's turn left out", len(frames), len(captureLines(t, c.golden)))
			}
			nudge := capturedNudge(t, c.golden)
			for _, f := range frames {
				if strings.Contains(f.Line, "[nudge]") || strings.Contains(f.Line, nudge) {
					t.Errorf("the worker's nudge reached the raw stream: %.120s", f.Line)
				}
			}
			if !strings.Contains(condensedLog(t, e, name), "[nudge]") {
				t.Error("the condensed log no longer marks the nudge")
			}
			requireResult(t, end, 1)
			if last, _ := parseObj(frames[len(frames)-1].Line); getStr(last, "type") != c.before {
				t.Errorf("the frame before the result is %.120s, want a %s line", frames[len(frames)-1].Line, c.before)
			}
		})
	}
}

// However the turn ends, the worker's result frame ends the raw stream — a spawn failure with no
// raw frame before it, an exit and an interrupt after the lines the process printed — carrying the
// outcome claude's own lines cannot.
func TestRawStreamEndsOnTheWorkersResult(t *testing.T) {
	init := `{"type":"system","subtype":"init","session_id":"s"}`
	for _, c := range []struct {
		name  string
		end   func(t *testing.T, e *Engine, sp *fakeSpawner, name string)
		lines []string
		check func(t *testing.T, r contracts.ResultEvent)
	}{
		{"spawn failure", func(t *testing.T, e *Engine, sp *fakeSpawner, name string) {
			sp.err = os.ErrPermission
			if err := e.Send(name, "go"); err != nil {
				t.Fatalf("Send: %v", err)
			}
		}, nil, func(t *testing.T, r contracts.ResultEvent) {
			if r.IsError == nil || !*r.IsError || r.Result == nil || !strings.HasPrefix(*r.Result, "spawn failed") {
				t.Errorf("result = %+v, want the spawn failure", r)
			}
		}},
		{"exit", func(t *testing.T, e *Engine, sp *fakeSpawner, name string) {
			if err := e.Send(name, "go"); err != nil {
				t.Fatalf("Send: %v", err)
			}
			p := sp.next(t)
			p.emit(init)
			p.closeLines()
		}, []string{init}, func(t *testing.T, r contracts.ResultEvent) {
			if r.IsError == nil || !*r.IsError || r.Result == nil || *r.Result != "session ended before a terminal result" {
				t.Errorf("result = %+v, want the session ending before a terminal result", r)
			}
		}},
		{"interrupt", func(t *testing.T, e *Engine, sp *fakeSpawner, name string) {
			if err := e.Send(name, "go"); err != nil {
				t.Fatalf("Send: %v", err)
			}
			p := sp.next(t)
			p.emit(init)
			ch, err := e.StreamRawResponse(context.Background(), name, nil, 0)
			if err != nil {
				t.Fatalf("StreamRawResponse: %v", err)
			}
			nextEvent(t, ch)
			if err := e.Interrupt(name); err != nil {
				t.Fatalf("Interrupt: %v", err)
			}
			p.waitKilled(t)
			drainFrames(t, ch)
		}, []string{init}, func(t *testing.T, r contracts.ResultEvent) {
			if r.Interrupted == nil || !*r.Interrupted {
				t.Errorf("result = %+v, want interrupted", r)
			}
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			e, sp := newTestEngine(t)
			snap, err := e.Create(contracts.HeadlessCreateRequest{})
			if err != nil {
				t.Fatalf("Create: %v", err)
			}
			c.end(t, e, sp, snap.Name)
			frames, end := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, 0))
			requireLines(t, "the raw stream", frameLines(frames), c.lines)
			c.check(t, requireResult(t, end, 1))
		})
	}
}

// A stdout line several read chunks long reaches the raw stream whole, in one frame.
func TestRawStreamFramesALineLongerThanAChunkWhole(t *testing.T) {
	captured := captureLines(t, claudeshim.GoldenHeadlessSuccess)
	at := slices.IndexFunc(captured, func(line string) bool {
		obj, _ := parseObj(line)
		return getStr(obj, "type") == "stream_event"
	})
	if at < 0 {
		t.Fatal("the success capture carries no stream_event line")
	}
	long := `{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"` +
		strings.Repeat("z", 3*streamReadChunk) + `"}}}`
	lines := slices.Insert(slices.Clone(captured), at+1, long)
	e, _ := newTestEngine(t)
	bufferedSpawn(e, lines)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	sendAndResolve(t, e, snap.Name)

	frames, end := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, 0))
	requireLines(t, "the raw stream", frameLines(frames), lines)
	requireResult(t, end, 1)
}

func TestRawStreamContextCancel(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if err := e.Send(snap.Name, "go"); err != nil {
		t.Fatalf("Send: %v", err)
	}
	sp.next(t)

	ctx, cancel := context.WithCancel(context.Background())
	ch, err := e.StreamRawResponse(ctx, snap.Name, nil, 0)
	if err != nil {
		t.Fatalf("StreamRawResponse: %v", err)
	}
	cancel()
	if evs := drainFrames(t, ch); len(evs) != 0 {
		t.Errorf("a cancelled stream framed %+v, want nothing", evs)
	}
	_ = e.End(snap.Name)
}

func TestRawStreamUnknownSession(t *testing.T) {
	e, _ := newTestEngine(t)
	if _, err := e.StreamRawResponse(context.Background(), "ghost", nil, 0); !IsUnknownSession(err) {
		t.Fatalf("raw stream of unknown = %v, want ErrUnknownSession", err)
	}
}

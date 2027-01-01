package headless

import (
	"context"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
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
	if err := e.Send(snap.Name, "go", false); err != nil {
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
	if err := e.Send(snap.Name, "go", false); err != nil {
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

// taggedFrames is the raw frames that carry a tag.
func taggedFrames(frames []RawFrame) []RawFrame {
	var tagged []RawFrame
	for _, f := range frames {
		if f.Tag != "" {
			tagged = append(tagged, f)
		}
	}
	return tagged
}

// taskNoticeLines is the task-status `system` notices among lines.
func taskNoticeLines(lines []string) []string {
	var notices []string
	for _, line := range lines {
		if event, _ := parseObj(line); getStr(event, "type") == "system" {
			switch getStr(event, "subtype") {
			case "task_started", "task_progress", "task_updated", "task_notification", "background_tasks_changed":
				notices = append(notices, line)
			}
		}
	}
	return notices
}

// runFigures is the cumulative figures a `result` line carries: its modelUsage summed over the
// models, and its total_cost_usd.
type runFigures struct {
	input, cacheRead, output, cost float64
}

func figuresOf(t *testing.T, line string) runFigures {
	t.Helper()
	event, _ := parseObj(line)
	if getStr(event, "type") != "result" {
		t.Fatalf("%.120s is not a result line", line)
	}
	number := func(m map[string]any, key string) float64 {
		n, ok := m[key].(float64)
		if !ok {
			t.Fatalf("the result line carries no %s", key)
		}
		return n
	}
	f := runFigures{cost: number(event, "total_cost_usd")}
	for model := range getMap(event, "modelUsage") {
		usage := getMap(getMap(event, "modelUsage"), model)
		f.input += number(usage, "inputTokens")
		f.cacheRead += number(usage, "cacheReadInputTokens")
		f.output += number(usage, "outputTokens")
	}
	return f
}

// Of the worker's exchange with the session the raw stream carries one line, the `result` of the
// nudge's turn, and its frame alone carries the nudge tag — on the stream that follows the turn live
// and on a replay from any frame's offset. The nudge the worker writes, the condensed log's [nudge]
// line and the rest of the main thread's lines of that turn stay out; the tag is in no line, so the
// offsets count the capture's own bytes. Where the run ends on the nudge's turn (TaskStop) the
// stream's last result line is that turn's, carrying the run's cumulative figures; where a delivery
// turn follows (WAITING) it is the delivery's, untagged.
func TestRawStreamTagsTheNudgeTurnsResult(t *testing.T) {
	for _, c := range []struct {
		golden      string
		settle      func(t *testing.T, armed chan armedTimer)
		endsOnNudge bool
		own, nudge  runFigures
	}{
		{
			golden: claudeshim.GoldenHeadlessNudgeWaiting,
			settle: func(*testing.T, chan armedTimer) {},
			own:    runFigures{4, 43288, 420, 0.00198753},
			nudge:  runFigures{6, 73056, 463, 0.002361785},
		},
		{
			golden: claudeshim.GoldenHeadlessNudgeTaskStop,
			settle: func(t *testing.T, armed chan armedTimer) {
				nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}
			},
			endsOnNudge: true,
			own:         runFigures{4, 43112, 425, 0.001967145},
			nudge:       runFigures{10, 133299, 687, 0.00314099},
		},
	} {
		t.Run(c.golden, func(t *testing.T) {
			e, sp := newTestEngine(t)
			armed := holdTimers(e)
			name, p := startTurn(t, e, sp)
			lines := captureLines(t, c.golden)
			rest := nudgeCapture(t, armed, p, c.golden)
			own := len(lines) - len(rest) - 1
			_, through := nudgeTurnSpan(t, rest)
			nudgeResult := rest[through]
			want := slices.Concat(taskNoticeLines(rest[:through]), rest[through:])

			// The live stream, opened at the nudge: each kept line is framed as the process prints it.
			_, _, atNudge := sessionFiles(t, e, name)
			ch, err := e.StreamRawResponse(context.Background(), name, nil, int(atNudge))
			if err != nil {
				t.Fatalf("StreamRawResponse: %v", err)
			}
			var live []RawFrame
			for _, line := range rest {
				p.emit(line)
				if len(live) == len(want) || line != want[len(live)] {
					continue
				}
				ev := nextEvent(t, ch)
				if ev.Kind != EventRaw || ev.Raw.Line != line {
					t.Fatalf("after %.80q the live stream framed %+v, want that line", line, ev)
				}
				if wantTag := map[bool]string{true: RawTagNudge}[line == nudgeResult]; ev.Raw.Tag != wantTag {
					t.Errorf("the live frame of %.80q carries the tag %q, want %q", line, ev.Raw.Tag, wantTag)
				}
				live = append(live, ev.Raw)
			}
			if len(live) != len(want) {
				t.Fatalf("the live stream framed %d lines after the nudge, want %d", len(live), len(want))
			}
			c.settle(t, armed)
			requireResult(t, nextEvent(t, ch), 1)
			if ev, open := <-ch; open {
				t.Fatalf("a frame after the result: %+v", ev)
			}

			// The replay from 0: the raw file's lines, the capture's own bytes, the same frames.
			frames, end := rawFramesOf(t, rawStreamFrom(t, e, name, 0))
			requireResult(t, end, 1)
			requireLines(t, "the raw stream", frameLines(frames), rawFileLines(t, e, name))
			requireLines(t, "the raw stream", frameLines(frames), slices.Concat(lines[:own+1], want))
			offset := 0
			for _, f := range frames {
				offset += len(f.Line) + 1
				if f.Offset != offset {
					t.Fatalf("frame %.80q carries offset %d, want %d (the capture's bytes through it)", f.Line, f.Offset, offset)
				}
			}
			if !slices.Equal(frames[own+1:], live) {
				t.Errorf("the replay's frames after the nudge are %+v, want the live stream's %+v", frames[own+1:], live)
			}
			tagged := taggedFrames(frames)
			if len(tagged) != 1 || tagged[0].Tag != RawTagNudge || tagged[0].Line != nudgeResult {
				t.Fatalf("the tagged frames are %+v, want the nudge turn's result alone, tagged %q", tagged, RawTagNudge)
			}

			// A reconnect at any frame's offset carries the tag on the same line.
			for i, f := range frames {
				resumed, resumedEnd := rawFramesOf(t, rawStreamFrom(t, e, name, f.Offset))
				if !slices.Equal(resumed, frames[i+1:]) {
					t.Fatalf("a reconnect at frame %d's offset %d resumed with %+v, want %+v", i, f.Offset, resumed, frames[i+1:])
				}
				if resumedEnd != end {
					t.Fatalf("a reconnect at frame %d's offset ended on %+v, want %+v", i, resumedEnd, end)
				}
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

			// The figures a reader counts: the last result line's.
			if got := figuresOf(t, lines[own]); got != c.own {
				t.Fatalf("the model's own result carries %+v, want %+v", got, c.own)
			}
			if got := figuresOf(t, tagged[0].Line); got != c.nudge {
				t.Errorf("the nudge turn's result carries %+v, want %+v", got, c.nudge)
			}
			var last RawFrame
			for _, f := range frames {
				if event, _ := parseObj(f.Line); getStr(event, "type") == "result" {
					last = f
				}
			}
			if (last == tagged[0]) != c.endsOnNudge {
				t.Errorf("the stream's last result line is %.120s (tag %q); ends on the nudge's turn = %v", last.Line, last.Tag, c.endsOnNudge)
			}
		})
	}
}

// A raw stream with no nudge in it carries no tag on any frame.
func TestRawStreamWithoutANudgeCarriesNoTag(t *testing.T) {
	e, _ := newTestEngine(t)
	bufferedSpawn(e, captureLines(t, claudeshim.GoldenHeadlessSuccess))
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	sendAndResolve(t, e, snap.Name)
	sendAndResolve(t, e, snap.Name)

	frames, _ := rawFramesOf(t, rawStreamFrom(t, e, snap.Name, 0))
	firstResultAt(t, frameLines(frames))
	if tagged := taggedFrames(frames); len(tagged) != 0 {
		t.Errorf("%d raw frames carry a tag, want none: %+v", len(tagged), tagged)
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
			if err := e.Send(name, "go", false); err != nil {
				t.Fatalf("Send: %v", err)
			}
		}, nil, func(t *testing.T, r contracts.ResultEvent) {
			if r.IsError == nil || !*r.IsError || r.Result == nil || !strings.HasPrefix(*r.Result, "spawn failed") {
				t.Errorf("result = %+v, want the spawn failure", r)
			}
		}},
		{"exit", func(t *testing.T, e *Engine, sp *fakeSpawner, name string) {
			if err := e.Send(name, "go", false); err != nil {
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
			if err := e.Send(name, "go", false); err != nil {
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
	if err := e.Send(snap.Name, "go", false); err != nil {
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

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
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// Slice 247 P2: beside its condensed log, each session keeps a raw file — every line the turns'
// processes print to stdout, in the order the engine reads them, less the main thread's lines of the
// nudge's own turn short of its `result` — with a byte size of its own.

// rawPath is the session's raw file.
func rawPath(name string) string { return filepath.Join(session.HeadlessLogDir(), name+".raw") }

// sessionFiles is the session's condensed log, its raw file and the raw size it counts.
func sessionFiles(t *testing.T, e *Engine, name string) (log, raw string, rawSize int64) {
	t.Helper()
	e.mu.Lock()
	defer e.mu.Unlock()
	s, ok := e.sessions[name]
	if !ok {
		t.Fatalf("no session %q", name)
	}
	return s.log.path, s.raw.path, s.rawSize
}

// rawFileLines is the session's raw file, line by line, failing the test when the size the session
// counts is not the file's.
func rawFileLines(t *testing.T, e *Engine, name string) []string {
	t.Helper()
	_, path, size := sessionFiles(t, e, name)
	body, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading the raw file: %v", err)
	}
	if int64(len(body)) != size {
		t.Errorf("the raw file is %d bytes, the session counts %d", len(body), size)
	}
	if len(body) == 0 {
		return nil
	}
	if body[len(body)-1] != '\n' {
		t.Fatalf("the raw file does not end on a whole line: %q", body)
	}
	return strings.Split(string(body[:len(body)-1]), "\n")
}

// requireLines fails the test unless got is want, line for line.
func requireLines(t *testing.T, what string, got, want []string) {
	t.Helper()
	if slices.Equal(got, want) {
		return
	}
	t.Errorf("%s holds %d lines, want %d", what, len(got), len(want))
	for i := 0; i < max(len(got), len(want)); i++ {
		var g, w string
		if i < len(got) {
			g = got[i]
		}
		if i < len(want) {
			w = want[i]
		}
		if g != w {
			t.Errorf("first difference at line %d:\n got %.200s\nwant %.200s", i, g, w)
			return
		}
	}
}

// bufferedSpawn hands the engine processes whose whole stdout is already buffered when the spawn
// returns, so lines the engine drains after the terminal result are there to drain.
func bufferedSpawn(e *Engine, lines []string) {
	e.spawn = func(_ context.Context, _ []string, _ string, _ []string, _ *sandbox.Scope, _ string) (process, error) {
		p := newFakeProcess()
		emitAll(p, lines)
		return p, nil
	}
}

// sendAndResolve sends one turn and waits for its result.
func sendAndResolve(t *testing.T, e *Engine, name string) {
	t.Helper()
	if err := e.Send(name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	response(t, e, name)
}

// condensedLog is the session's condensed log, byte for byte.
func condensedLog(t *testing.T, e *Engine, name string) string {
	t.Helper()
	path, _, _ := sessionFiles(t, e, name)
	body, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading the condensed log: %v", err)
	}
	return string(body)
}

// The raw file holds every stdout line of a turn — partial messages included — and what the engine
// drains after the terminal result, which the condensed log ignores, in order and byte for byte.
func TestRawFileHoldsEveryStdoutLine(t *testing.T) {
	captured := captureLines(t, claudeshim.GoldenHeadlessSuccess)
	if len(withoutPartialMessages(captured)) == len(captured) {
		t.Fatal("the success capture carries no stream_event line")
	}
	trailing := []string{`{"type":"system","subtype":"after_the_result"}`, "", "not stream-json"}

	run := func(t *testing.T, lines []string) (*Engine, string) {
		e, _ := newTestEngine(t)
		clock := time.Date(2026, 10, 18, 12, 0, 0, 0, time.UTC)
		e.now = func() time.Time { return clock }
		bufferedSpawn(e, lines)
		snap, err := e.Create(contracts.HeadlessCreateRequest{})
		if err != nil {
			t.Fatalf("Create: %v", err)
		}
		sendAndResolve(t, e, snap.Name)
		return e, snap.Name
	}

	e, name := run(t, slices.Concat(captured, trailing))
	requireLines(t, "the raw file", rawFileLines(t, e, name), slices.Concat(captured, trailing))

	bare, bareName := run(t, captured)
	requireLines(t, "the raw file without trailing output", rawFileLines(t, bare, bareName), captured)
	if got, want := condensedLog(t, e, name), condensedLog(t, bare, bareName); got != want {
		t.Errorf("trailing output moved the condensed log:\n%s\nwant\n%s", got, want)
	}

	// A second turn appends to the same file.
	sendAndResolve(t, e, name)
	requireLines(t, "the raw file after a second turn", rawFileLines(t, e, name), slices.Concat(captured, trailing, captured, trailing))
}

// nudgeTurnSpan is where a nudge capture's nudge turn lies in the lines it carries after the nudge
// was written: from its first line, the `system`/`init` that opens it, through the `result` that
// ends it.
func nudgeTurnSpan(t *testing.T, rest []string) (from, through int) {
	t.Helper()
	if opener, _ := parseObj(rest[0]); getStr(opener, "type") != "system" || getStr(opener, "subtype") != "init" {
		t.Fatalf("the nudge's turn opens on %.120s, want system/init", rest[0])
	}
	return 0, firstResultAt(t, rest)
}

// The WAITING capture: of the nudge's turn — its init, its partial messages, the WAITING text and its
// result — the raw file keeps the result line alone, and the delivery turn after it is there whole.
func TestRawFileKeepsOnlyTheResultOfANudgeTurnAnsweredWaiting(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)

	lines := captureLines(t, claudeshim.GoldenHeadlessNudgeWaiting)
	rest := nudgeCapture(t, armed, p, claudeshim.GoldenHeadlessNudgeWaiting)
	own := len(lines) - len(rest) - 1
	_, through := nudgeTurnSpan(t, rest)
	if waiting := assistantTextAt(t, rest, nudgeWaiting); waiting > through {
		t.Fatalf("the WAITING text lies outside the nudge's turn")
	}
	emitAll(p, rest)
	response(t, e, name)

	raw := rawFileLines(t, e, name)
	requireLines(t, "the raw file", raw, slices.Concat(lines[:own+1], rest[through:]))
	if noted := lines[assistantTextAt(t, lines, "NOTED")]; !slices.Contains(raw, noted) {
		t.Error("the delivery turn's NOTED is missing from the raw file")
	}
	if !strings.Contains(condensedLog(t, e, name), "WAITING") {
		t.Error("the condensed log no longer shows the nudge's turn")
	}
}

// The TaskStop capture: of the nudge's turn — ToolSearch, TaskStop, their results, the main thread's
// status lines, the closing text and result — the raw file keeps the stopped task's status notices
// and the result line, nothing else.
func TestRawFileKeepsTheTaskNoticesAndTheResultOfANudgeTurnStoppingTheTask(t *testing.T) {
	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)

	lines := captureLines(t, claudeshim.GoldenHeadlessNudgeTaskStop)
	rest := nudgeCapture(t, armed, p, claudeshim.GoldenHeadlessNudgeTaskStop)
	own := len(lines) - len(rest) - 1
	_, through := nudgeTurnSpan(t, rest)
	var notices, subtypes []string
	for _, line := range rest[:through+1] {
		if obj, _ := parseObj(line); getStr(obj, "type") == "system" {
			switch sub := getStr(obj, "subtype"); sub {
			case "task_updated", "task_notification", "background_tasks_changed":
				notices = append(notices, line)
				subtypes = append(subtypes, sub)
			}
		}
	}
	if want := []string{"task_updated", "task_notification", "background_tasks_changed"}; !slices.Equal(subtypes, want) {
		t.Fatalf("the nudge's turn carries the task notices %q, want %q", subtypes, want)
	}
	emitAll(p, rest)
	nextTimer(t, armed, deliveryQuietWindow).fire <- time.Time{}
	response(t, e, name)

	requireLines(t, "the raw file", rawFileLines(t, e, name), slices.Concat(lines[:own+1], notices, rest[through:]))
}

// A background sub-agent's own lines inside the nudge's turn stay in the raw file, in order, while
// the main thread's lines around them, short of the turn's result, stay out. A sub-agent talking during the nudge's turn
// cannot be staged on demand, so the sub-agent capture's lines carrying a parent_tool_use_id are
// spliced one after each main-thread line of the WAITING capture's nudge turn, before its result.
func TestRawFileKeepsASubagentsLinesInsideTheNudgeTurn(t *testing.T) {
	var subagent []string
	kinds := map[string]bool{}
	for _, line := range captureLines(t, claudeshim.GoldenHeadlessSubagents) {
		if obj, _ := parseObj(line); getStr(obj, "parent_tool_use_id") != "" {
			subagent = append(subagent, line)
			kinds[getStr(obj, "type")] = true
		}
	}
	if !kinds["assistant"] || !kinds["user"] {
		t.Fatalf("the sub-agent capture's own lines are of the types %v, want assistant and user", kinds)
	}

	e, sp := newTestEngine(t)
	armed := holdTimers(e)
	name, p := startTurn(t, e, sp)

	lines := captureLines(t, claudeshim.GoldenHeadlessNudgeWaiting)
	rest := nudgeCapture(t, armed, p, claudeshim.GoldenHeadlessNudgeWaiting)
	own := len(lines) - len(rest) - 1
	_, through := nudgeTurnSpan(t, rest)
	var spliced []string
	next := 0
	for _, line := range rest[:through] {
		spliced = append(spliced, line)
		if next < len(subagent) {
			spliced = append(spliced, subagent[next])
			next++
		}
	}
	spliced = slices.Concat(spliced, subagent[next:], rest[through:])
	emitAll(p, spliced)
	response(t, e, name)

	requireLines(t, "the raw file", rawFileLines(t, e, name), slices.Concat(lines[:own+1], subagent, rest[through:]))
}

// A send that ends inside the nudge's turn leaves the next send with nothing left out and no line
// tagged.
func TestRawFileSuppressionEndsWithTheSend(t *testing.T) {
	for _, c := range []struct {
		name string
		end  func(t *testing.T, e *Engine, name string, p *fakeProcess)
	}{
		{"interrupt", func(t *testing.T, e *Engine, name string, _ *fakeProcess) {
			if err := e.Interrupt(name); err != nil {
				t.Fatalf("Interrupt: %v", err)
			}
		}},
		{"process exit", func(_ *testing.T, _ *Engine, _ string, p *fakeProcess) { p.closeLines() }},
	} {
		t.Run(c.name, func(t *testing.T) {
			e, sp := newTestEngine(t)
			armed := holdTimers(e)
			name, p := startTurn(t, e, sp)

			lines := captureLines(t, claudeshim.GoldenHeadlessNudgeWaiting)
			rest := nudgeCapture(t, armed, p, claudeshim.GoldenHeadlessNudgeWaiting)
			own := len(lines) - len(rest) - 1
			_, through := nudgeTurnSpan(t, rest)
			emitAll(p, rest[:through/2])
			for deadline := time.Now().Add(3 * time.Second); len(p.lines) > 0; time.Sleep(time.Millisecond) {
				if time.Now().After(deadline) {
					t.Fatal("the engine did not read every line within 3s")
				}
			}
			c.end(t, e, name, p)
			response(t, e, name)

			next := captureLines(t, claudeshim.GoldenHeadlessSuccess)
			if err := e.Send(name, "again", false); err != nil {
				t.Fatalf("Send: %v", err)
			}
			emitAll(sp.next(t), next)
			response(t, e, name)

			requireLines(t, "the raw file", rawFileLines(t, e, name), slices.Concat(lines[:own+1], next))
			frames, _ := rawFramesOf(t, rawStreamFrom(t, e, name, 0))
			if tagged := taggedFrames(frames); len(tagged) != 0 {
				t.Errorf("%d raw frames carry a tag, want none: %+v", len(tagged), tagged)
			}
		})
	}
}

// What the raw file keeps, line by line, as the tracker positions it: the main thread's lines of the
// nudge's own turn are left out — a line that is not stream-json among them — save its `result`,
// which is kept and tagged; every other line is kept untagged, R3a's accepted residue included.
func TestObserveLineKeepsOfTheNudgeTurnItsResultTagged(t *testing.T) {
	// nudged is a tracker past the model's own result, with task a running and nudged.
	nudged := func(t *testing.T) *turnTracker {
		t.Helper()
		tr := newTurnTracker()
		for _, line := range []string{
			`{"type":"system","subtype":"init"}`,
			`{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`,
			`{"type":"result","result":"own"}`,
		} {
			if _, keep := tr.observeLine(obj(t, line)); keep != rawKept {
				t.Fatalf("%s: keep = %d before the nudge, want kept untagged", line, keep)
			}
		}
		tr.nudge()
		return tr
	}
	type fed struct {
		line string
		keep rawKeep
	}
	run := func(t *testing.T, tr *turnTracker, lines []fed) {
		t.Helper()
		for _, f := range lines {
			event, _ := parseObj(f.line)
			if _, keep := tr.observeLine(event); keep != f.keep {
				t.Errorf("%s: keep = %d, want %d", f.line, keep, f.keep)
			}
		}
	}

	t.Run("the nudge's turn and nothing around it", func(t *testing.T) {
		run(t, nudged(t), []fed{
			{`{"type":"system","subtype":"init"}`, rawOmitted},
			{`{"type":"stream_event","parent_tool_use_id":null,"event":{"type":"content_block_delta"}}`, rawOmitted},
			{`not stream-json`, rawOmitted},
			{`{"type":"system","subtype":"status"}`, rawOmitted},
			{`{"type":"assistant","parent_tool_use_id":"toolu_1","message":{"content":[{"type":"text","text":"sub"}]}}`, rawKept},
			{`{"type":"stream_event","parent_tool_use_id":"toolu_1","event":{"type":"content_block_delta"}}`, rawKept},
			{`{"type":"user","parent_tool_use_id":"toolu_1","message":{"content":[{"type":"tool_result"}]}}`, rawKept},
			{`{"type":"assistant","parent_tool_use_id":null,"message":{"content":[{"type":"tool_use","name":"TaskStop"}]}}`, rawOmitted},
			{`{"type":"system","subtype":"task_updated","task_id":"a"}`, rawKept},
			{`{"type":"system","subtype":"task_progress","task_id":"a"}`, rawKept},
			{`{"type":"system","subtype":"task_notification","task_id":"a"}`, rawKept},
			{`{"type":"system","subtype":"background_tasks_changed"}`, rawKept},
			{`{"type":"system","subtype":"task_started","task_id":"b"}`, rawKept},
			{`{"type":"user","parent_tool_use_id":null,"message":{"content":[{"type":"tool_result"}]}}`, rawOmitted},
			{`{"type":"assistant","parent_tool_use_id":null,"message":{"content":[{"type":"text","text":"WAITING"}]}}`, rawOmitted},
			{`{"type":"result","result":"WAITING"}`, rawKeptNudge},
			{`not stream-json`, rawKept},
			{`{"type":"system","subtype":"init"}`, rawKept},
			{`{"type":"assistant","parent_tool_use_id":null,"message":{"content":[{"type":"text","text":"a delivered"}]}}`, rawKept},
			{`{"type":"result","result":"a delivered"}`, rawKept},
		})
	})

	t.Run("a nudge's turn that answers in other words", func(t *testing.T) {
		run(t, nudged(t), []fed{
			{`{"type":"system","subtype":"init"}`, rawOmitted},
			{`{"type":"result","result":"Stopped the task."}`, rawKeptNudge},
			{`{"type":"result","result":"WAITING"}`, rawKept},
		})
	})

	t.Run("a wakeup's turn", func(t *testing.T) {
		run(t, nudged(t), []fed{
			{`{"type":"command_lifecycle","state":"started"}`, rawKept},
			{`{"type":"system","subtype":"init"}`, rawKept},
			{`{"type":"result","result":"AWAKE"}`, rawKept},
		})
	})

	t.Run("a turn opening with a delivery still owed", func(t *testing.T) {
		run(t, nudged(t), []fed{
			{`{"type":"system","subtype":"task_notification","task_id":"a"}`, rawKept},
			{`{"type":"system","subtype":"init"}`, rawKept},
			{`{"type":"assistant","parent_tool_use_id":null,"message":{"content":[{"type":"text","text":"WAITING"}]}}`, rawKept},
			{`{"type":"result","result":"WAITING"}`, rawKept},
		})
	})

	t.Run("no nudge written", func(t *testing.T) {
		run(t, newTurnTracker(), []fed{
			{`{"type":"system","subtype":"init"}`, rawKept},
			{`not stream-json`, rawKept},
			{`{"type":"result","result":"WAITING"}`, rawKept},
		})
	})
}

// A raw file Create cannot make leaves no condensed log behind and the name free.
func TestCreateWithoutARawFileLeavesNothingBehind(t *testing.T) {
	e, _ := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if err := e.End(snap.Name); err != nil {
		t.Fatalf("End: %v", err)
	}
	if err := os.Mkdir(rawPath(snap.Name), 0o755); err != nil {
		t.Fatalf("blocking the raw file: %v", err)
	}
	if _, err := e.Create(contracts.HeadlessCreateRequest{}); err == nil {
		t.Fatal("Create succeeded without its raw file")
	}
	if _, err := os.Stat(filepath.Join(session.HeadlessLogDir(), snap.Name+".log")); !os.IsNotExist(err) {
		t.Errorf("the condensed log outlived the failed Create (stat err = %v)", err)
	}
	if err := os.Remove(rawPath(snap.Name)); err != nil {
		t.Fatalf("unblocking the raw file: %v", err)
	}
	again, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if again.Name != snap.Name {
		t.Errorf("the failed Create held %q (reallocated %q)", snap.Name, again.Name)
	}
}

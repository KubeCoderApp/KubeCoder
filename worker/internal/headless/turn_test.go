package headless

import (
	"encoding/json"
	"slices"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/claudeshim"
)

// obj parses a JSON literal into a stream-json event map for the tracker tests. The literals carry
// the fields the captures carry — `is_backgrounded` and `owned_by_subagent` on a `task_started` are
// what decide whether a completion owes this conversation a delivery turn of its own.
func obj(t *testing.T, raw string) map[string]any {
	t.Helper()
	var m map[string]any
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		t.Fatalf("bad test json %q: %v", raw, err)
	}
	return m
}

// TestTurnTracker covers the six documented Python cases — one-shot; inline sub-agent; single
// background task; multiple concurrent background tasks; errored result; untracked-id notification,
// the fourth restated where the new rule redefines its verdict — plus the cases the captured streams
// and card #840 add: a completion delivered mid-turn, a sub-agent's own tasks, several tasks left
// running at the yield, and the repeats the stream emits.
func TestTurnTracker(t *testing.T) {
	t.Run("one-shot result is terminal", func(t *testing.T) {
		tr := newTurnTracker()
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("bare result should be terminal")
		}
	})

	t.Run("inline sub-agent already cleared by result", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":false}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("a foreground sub-agent's completion IS its tool_result, so the result is terminal")
		}
	})

	t.Run("single background task yields then completes", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result while a background task is pending is NOT terminal (background yield)")
		}
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result after the background task completes IS terminal")
		}
	})

	// Restated against the new rule: two completions owe two delivery turns, whichever side of the
	// model's own result each one landed on. Under the retired rule this stream ended at the first
	// delivery, with the second still queued.
	t.Run("multiple concurrent background tasks", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"b","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result with one task still pending is NOT terminal")
		}
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"b"}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("the first delivery is NOT terminal: the second completion is still queued")
		}
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("the second delivery IS terminal")
		}
	})

	t.Run("errored result is terminal even with work pending", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		if !tr.observe(obj(t, `{"type":"result","is_error":true}`)) {
			t.Fatal("an errored result is terminal even with pending work")
		}
	})

	t.Run("untracked-id notification ignored", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"zzz"}`)) // unknown id
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("an untracked notification must not clear a real pending task")
		}
	})

	// TS-215-06 (V01): the defect card #840 reported. The completion lands while the model is still
	// working, so the CLI queues it and delivers it in a follow-up turn of its own; ending the turn on
	// the model's own result closes stdin with that completion still queued.
	t.Run("a completion delivered mid-turn holds the turn past the model's own result", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("the model's own result is NOT terminal while the completion is still queued")
		}
		if !tr.awaitingDelivery() {
			t.Fatal("the turn is held open by an undelivered completion and nothing else")
		}
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("the delivery turn's result IS terminal")
		}
	})

	// TS-215-07 (V02, V03): a sub-agent's own tasks are delivered into that sub-agent, so they owe the
	// parent turn nothing — but the Agents dispatched into the background each do.
	t.Run("a sub-agent's own task owes the parent no delivery", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"agent","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"inner","is_backgrounded":false,"owned_by_subagent":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"inner"}`))
		if tr.awaitingDelivery() {
			t.Fatal("a sub-agent's own completion must not read as a delivery the parent is owed")
		}
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result with the sub-agent still running is NOT terminal")
		}
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"agent"}`))
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result after the sub-agent completes IS terminal")
		}
	})

	// TS-215-12 (V02): card #840's own incident — several backgrounded tasks left running when the
	// model ends its turn. Each owes a delivery turn of its own, so counting one delivery for the
	// whole yield closes stdin with the rest queued behind it.
	t.Run("several tasks running at the yield owe a delivery turn each", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"b","is_backgrounded":true}`))
		if tr.observe(obj(t, `{"type":"result","result":"two dispatched"}`)) {
			t.Fatal("the model yielded with both tasks running: NOT terminal")
		}
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"b"}`))
		tr.observe(obj(t, `{"type":"system","subtype":"init"}`))
		if tr.observe(obj(t, `{"type":"result","result":"a done"}`)) {
			t.Fatal("delivery 1 of 2 is NOT terminal: b's completion is still queued")
		}
		if !tr.awaitingDelivery() {
			t.Fatal("one delivery is still outstanding and nothing is running")
		}
		tr.observe(obj(t, `{"type":"system","subtype":"init"}`))
		if !tr.observe(obj(t, `{"type":"result","result":"b done"}`)) {
			t.Fatal("delivery 2 of 2 IS terminal")
		}
	})

	// TS-215-08 (V01): the stream repeats both bookkeeping events for an id it has already accounted
	// for; re-tracking one would hold the turn open for work that is over.
	t.Run("repeated start and notification for one id are accounted once", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("the model's own result is NOT terminal while the one completion is still queued")
		}
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("one completion owes one delivery, however often the stream repeats it")
		}
	})

	// #962 (V09): a Bash call that hits its timeout starts in the foreground and `task_updated` moves
	// it to the background. Notified mid-turn and not consumed there, its completion is delivered in a
	// turn of its own, which the model's own result must not be taken for.
	t.Run("a task moved to the background owes a delivery turn", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":false}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_updated","task_id":"a","patch":{"is_backgrounded":true}}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a","status":"completed"}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("the model's own result is NOT terminal while the moved task's completion is queued")
		}
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("the delivery turn's result IS terminal")
		}
	})

	t.Run("a sub-agent's own task moved to the background owes the parent nothing", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"inner","is_backgrounded":false,"owned_by_subagent":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_updated","task_id":"inner","patch":{"is_backgrounded":true}}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"inner"}`))
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("a sub-agent's own completion is delivered into it, moved or not: the result is terminal")
		}
	})

	t.Run("no patch but the move to the background changes what a task owes", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"fg","is_backgrounded":false}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"bg","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_updated","task_id":"fg","patch":{"status":"completed"}}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_updated","task_id":"bg","patch":{"is_backgrounded":false}}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"fg"}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"bg"}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("the backgrounded task still owes its delivery turn")
		}
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("one delivery turn is owed, the backgrounded task's alone")
		}
	})

	// V10: a `stopped` task can still be followed by a delivery turn, so its notification is charged
	// like any other; the quiet window releases a charge the CLI never pays.
	t.Run("a stopped task's notification charges a delivery like any other", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		if tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("result with the task running is NOT terminal")
		}
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a","status":"stopped"}`))
		if !tr.awaitingDelivery() {
			t.Fatal("the stopped task's notification charged no delivery")
		}
		if !tr.observe(obj(t, `{"type":"result"}`)) {
			t.Fatal("the delivery turn's result IS terminal")
		}
	})
}

// TestAwaitingDeliveryOnlyOnTheAmbiguousEnd (V05): the engine's quiet window may resolve exactly one
// state — a completion the CLI never delivered, on a stream that has gone silent. A turn with work
// still running is never it, whatever else is outstanding: resolving one is what reaps live
// sub-agents.
func TestAwaitingDeliveryOnlyOnTheAmbiguousEnd(t *testing.T) {
	t.Run("a turn with nothing outstanding is not awaiting anything", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"result"}`))
		if tr.awaitingDelivery() {
			t.Fatal("a resolved turn owes no delivery")
		}
	})

	t.Run("a turn with work still running is never awaiting a delivery", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"b","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		tr.observe(obj(t, `{"type":"result"}`))
		if tr.awaitingDelivery() {
			t.Fatal("task b is still running: the window must never resolve this turn")
		}
	})

	// #961 fault 2 (V07): bookkeeping trails a result — a wakeup's turn closes on a `command_lifecycle`
	// that lands after its result — and disarming the window on it leaves a delivery charged that
	// never comes holding the turn open for good. An event of a type the tracker does not know is
	// taken as bookkeeping too.
	t.Run("bookkeeping trailing a result leaves the window armed", func(t *testing.T) {
		tr := owingADelivery(t)
		for _, line := range []string{
			`{"type":"system","subtype":"background_tasks_changed"}`,
			`{"type":"system","subtype":"task_updated","task_id":"a","patch":{"status":"completed"}}`,
			`{"type":"rate_limit_event"}`,
			`{"type":"command_lifecycle","state":"completed"}`,
			`{"type":"not_an_event_the_cli_emits_today"}`,
		} {
			tr.observe(obj(t, line))
			if !tr.awaitingDelivery() {
				t.Fatalf("%s disarmed the window", line)
			}
		}
	})

	// V08: the events of a new turn disarm the window, and bookkeeping inside that turn does not
	// re-arm it — resolving a turn under way closes stdin under live work.
	t.Run("a turn opening disarms the window until its own result", func(t *testing.T) {
		for _, line := range []string{
			`{"type":"system","subtype":"init"}`,
			`{"type":"command_lifecycle","state":"started"}`,
			`{"type":"assistant"}`,
			`{"type":"user"}`,
			`{"type":"stream_event"}`,
		} {
			tr := owingADelivery(t)
			tr.observe(obj(t, line))
			if tr.awaitingDelivery() {
				t.Errorf("%s left the window armed", line)
			}
			tr.observe(obj(t, `{"type":"rate_limit_event"}`))
			if tr.awaitingDelivery() {
				t.Errorf("bookkeeping after %s re-armed the window inside a turn", line)
			}
		}
	})
}

// owingADelivery is a tracker just past the model's own result, owing the delivery of a completion
// notified mid-turn.
func owingADelivery(t *testing.T) *turnTracker {
	t.Helper()
	tr := newTurnTracker()
	tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
	tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
	if tr.observe(obj(t, `{"type":"result"}`)) {
		t.Fatal("the model's own result is NOT terminal while the completion is still queued")
	}
	if !tr.awaitingDelivery() {
		t.Fatal("the turn is held open by an undelivered completion and nothing else")
	}
	return tr
}

// captureEnd is where a capture's send ends under the tracker.
type captureEnd int

const (
	onLastResult  captureEnd = iota // the terminal result is the stream's last
	onFirstResult                   // the model's own result: nothing after it is owed to the send
	onQuietWindow                   // no result is terminal, and the stream ends owing a delivery
)

// TestTurnTrackerOverTheCaptures (V04, V13) is what proves the rule rather than asserting it: over
// every committed capture of the real binary, the tracker ends the send where the stream says the
// work is done — for a turn that backgrounds work, the stream's LAST result, past which nothing is
// queued.
func TestTurnTrackerOverTheCaptures(t *testing.T) {
	captures := []struct {
		name string
		end  captureEnd
		// nudged: the worker's nudge is written right after the model's own result, where capture.sh
		// wrote the capture's second envelope.
		nudged bool
	}{
		{claudeshim.GoldenHeadlessSuccess, onLastResult, false},
		{claudeshim.GoldenHeadlessError, onLastResult, false},
		{claudeshim.GoldenHeadlessTask, onLastResult, false},
		{claudeshim.GoldenHeadlessTaskMidTurn, onLastResult, false},
		{claudeshim.GoldenHeadlessSubagents, onLastResult, false},
		// #962: the moved task's completion lands after the model's own result and is delivered.
		{claudeshim.GoldenHeadlessTaskMoved, onLastResult, false},
		// #961 fault 1 (ruling D1): the completion the model consumed inside its turn is charged a
		// delivery the CLI never runs.
		{claudeshim.GoldenHeadlessTaskAbsorbed, onQuietWindow, false},
		// A wakeup owes the send nothing: its turn runs in a send only while something else holds it.
		{claudeshim.GoldenHeadlessWakeup, onFirstResult, false},
		// V05: the task stopped inside the nudge's turn is charged like any other, and the nudge turn's
		// result does not pay it.
		{claudeshim.GoldenHeadlessNudgeTaskStop, onQuietWindow, true},
		// V05: after WAITING the send is held until the kept task's delivery turn.
		{claudeshim.GoldenHeadlessNudgeWaiting, onLastResult, true},
	}
	for _, c := range captures {
		t.Run(c.name, func(t *testing.T) {
			tracker := newTurnTracker()
			terminalAt := -1
			var resultsAt []int
			for i, line := range captureLines(t, c.name) {
				event, ok := parseObj(line)
				if !ok {
					t.Fatalf("line %d is not a stream-json event: %s", i+1, line)
				}
				if getStr(event, "type") == "result" {
					resultsAt = append(resultsAt, i)
				}
				if getStr(event, "type") == "system" && getStr(event, "subtype") == "task_started" {
					if _, carried := event["is_backgrounded"]; !carried {
						t.Errorf("task_started at event %d carries no is_backgrounded: the rule reads it", i+1)
					}
				}
				if tracker.observe(event) && terminalAt < 0 {
					terminalAt = i
				}
				if c.nudged && len(resultsAt) == 1 && resultsAt[0] == i {
					if !tracker.nudgeDue() {
						t.Fatal("the model's own result left no running task for the nudge to name")
					}
					tracker.nudge()
				}
			}
			if len(resultsAt) == 0 {
				t.Fatal("the capture carries no result event")
			}
			want := -1
			switch c.end {
			case onLastResult:
				want = resultsAt[len(resultsAt)-1]
			case onFirstResult:
				want = resultsAt[0]
			}
			if terminalAt != want {
				t.Errorf("terminal result at event %d, want %d (0: none)", terminalAt+1, want+1)
			}
			if got := tracker.awaitingDelivery(); got != (c.end == onQuietWindow) {
				t.Errorf("the capture ends awaiting a delivery = %v, want %v", got, c.end == onQuietWindow)
			}
		})
	}
}

// TestQuietWindowArmsBetweenTurnsOverTheWakeupCapture (V07, V08): over card #961's sequence, the
// window is armed right after the model's own result, disarmed from the wakeup turn's opening
// `command_lifecycle` through that turn, and armed again from the wakeup's result on — the
// `command_lifecycle` trailing it included.
func TestQuietWindowArmsBetweenTurnsOverTheWakeupCapture(t *testing.T) {
	lines := wakeupAfterAbsorbedCompletions(t)
	var resultsAt []int
	for i, line := range lines {
		if event, _ := parseObj(line); getStr(event, "type") == "result" {
			resultsAt = append(resultsAt, i)
		}
	}
	if len(resultsAt) != 2 {
		t.Fatalf("the wakeup capture carries %d results, want the model's own and the wakeup's", len(resultsAt))
	}
	own, wakeup := resultsAt[0], resultsAt[1]

	tr := newTurnTracker()
	for i, line := range lines {
		event, _ := parseObj(line)
		if tr.observe(event) {
			t.Fatalf("event %d is terminal: two deliveries are still owed", i+1)
		}
		if got, want := tr.awaitingDelivery(), i == own || i >= wakeup; got != want {
			t.Errorf("after event %d (%s) the window is armed = %v, want %v", i+1, getStr(event, "type"), got, want)
		}
	}
}

func TestExtractSessionID(t *testing.T) {
	if got := extractSessionID(obj(t, `{"type":"system","subtype":"init","session_id":"s1"}`)); got != "s1" {
		t.Errorf("init session id = %q, want s1", got)
	}
	if got := extractSessionID(obj(t, `{"type":"result","session_id":"s2"}`)); got != "s2" {
		t.Errorf("result session id = %q, want s2", got)
	}
	if got := extractSessionID(obj(t, `{"type":"assistant"}`)); got != "" {
		t.Errorf("assistant session id = %q, want empty", got)
	}
}

func TestExtractResult(t *testing.T) {
	text, isErr, ok := extractResult(obj(t, `{"type":"result","result":"done","is_error":false}`))
	if !ok || text != "done" || isErr {
		t.Errorf("extractResult = (%q,%v,%v)", text, isErr, ok)
	}
	if _, _, ok := extractResult(obj(t, `{"type":"assistant"}`)); ok {
		t.Error("non-result should report ok=false")
	}
}

// TS-216-02 (V10): the accumulator joins the texts it is given in order, keeps the last error flag,
// and lets a textless result contribute nothing — a result event carries no text when the turn was
// interrupted or the CLI reported only a duration.
func TestTurnResultAccumulates(t *testing.T) {
	var r turnResult
	if !r.empty() {
		t.Error("a fresh turnResult should be empty")
	}
	for _, line := range []string{
		`{"type":"result","result":"first","is_error":true}`,
		`{"type":"assistant"}`,
		`{"type":"result","duration_ms":10}`,
		`{"type":"result","result":"second"}`,
	} {
		r.observe(obj(t, line), false)
	}
	if got := r.text(); got != "first\n\nsecond" {
		t.Errorf("text = %q, want the two texts joined with no empty part between them", got)
	}
	if r.isError {
		t.Error("isError should be the last result's false, not the first's true")
	}
	if r.empty() {
		t.Error("a turnResult holding text should not be empty")
	}

	// An omitted result contributes no text, and still reports how the turn ended.
	r.observe(obj(t, `{"type":"result","result":"the nudge's reply","is_error":true}`), true)
	if got := r.text(); got != "first\n\nsecond" {
		t.Errorf("text = %q, want the omitted result's text left out", got)
	}
	if !r.isError {
		t.Error("isError should be the omitted last result's true")
	}
}

// R1 (V02, V04): the nudge is due once a result — the model's own or a delivery turn's — leaves tasks
// running and no turn has opened since; it names every such task in start order, with its
// description, and never names a task twice.
func TestNudgeNamesEachRunningTaskOnce(t *testing.T) {
	tr := newTurnTracker()
	tr.observe(obj(t, `{"type":"system","subtype":"init"}`))
	tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"b","description":"Sleep b","is_backgrounded":true}`))
	tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","description":"Sleep a","is_backgrounded":true}`))
	if tr.nudgeDue() {
		t.Fatal("no nudge is due inside the model's own turn")
	}
	tr.observe(obj(t, `{"type":"result","result":"started"}`))
	if !tr.nudgeDue() {
		t.Fatal("a nudge is due: the result left two tasks running")
	}
	if got := tr.nudge(); !slices.Equal(got, []namedTask{{"b", "Sleep b"}, {"a", "Sleep a"}}) {
		t.Errorf("the nudge names %v, want both tasks in start order", got)
	}
	if tr.nudgeDue() {
		t.Fatal("no nudge is due for tasks a nudge already named")
	}
	tr.observe(obj(t, `{"type":"system","subtype":"init"}`))
	tr.observe(obj(t, `{"type":"result","result":"WAITING"}`))
	if tr.nudgeDue() {
		t.Fatal("after WAITING no nudge is due: both tasks were named")
	}

	// a's delivery turn starts another task: after its result only that one is named, b never again.
	tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
	tr.observe(obj(t, `{"type":"system","subtype":"init"}`))
	tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"c","description":"Sleep c","is_backgrounded":true}`))
	if tr.nudgeDue() {
		t.Fatal("no nudge is due while a turn is under way")
	}
	tr.observe(obj(t, `{"type":"result","result":"a delivered"}`))
	if got := tr.nudge(); !slices.Equal(got, []namedTask{{"c", "Sleep c"}}) {
		t.Errorf("the second nudge names %v, want the new task alone", got)
	}
}

// D2, A1 (V03): what the reply leaves out once the worker has nudged. The turn known to be the
// nudge's is omitted whole; a turn the stream cannot tell from a delivery's keeps its text unless
// that text is WAITING.
func TestReplyOmitsTheNudgeExchange(t *testing.T) {
	// nudged is a tracker past the model's own result, with tasks a and b running and nudged.
	nudged := func(t *testing.T) *turnTracker {
		t.Helper()
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"b","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"result","result":"own"}`))
		tr.nudge()
		return tr
	}
	// reply feeds lines the way runTurn does and returns the texts the reply keeps.
	reply := func(t *testing.T, tr *turnTracker, lines ...string) []string {
		t.Helper()
		var r turnResult
		for _, line := range lines {
			event := obj(t, line)
			r.observe(event, tr.omitsFromReply(event))
			tr.observe(event)
		}
		return r.texts
	}

	t.Run("WAITING is kept when no nudge was written", func(t *testing.T) {
		if got := reply(t, newTurnTracker(), `{"type":"result","result":"WAITING"}`); !slices.Equal(got, []string{"WAITING"}) {
			t.Errorf("reply = %q, want the model's own WAITING", got)
		}
	})

	t.Run("the nudge's turn is omitted whole and a delivery after it kept", func(t *testing.T) {
		got := reply(t, nudged(t),
			`{"type":"system","subtype":"init"}`,
			`{"type":"result","result":"Keeping both."}`,
			`{"type":"system","subtype":"task_notification","task_id":"a"}`,
			`{"type":"system","subtype":"init"}`,
			`{"type":"result","result":"a delivered"}`)
		if !slices.Equal(got, []string{"a delivered"}) {
			t.Errorf("reply = %q, want the delivery's text alone", got)
		}
	})

	t.Run("a turn opening with a delivery owed keeps its text", func(t *testing.T) {
		got := reply(t, nudged(t),
			`{"type":"system","subtype":"task_notification","task_id":"a"}`,
			`{"type":"system","subtype":"init"}`,
			`{"type":"result","result":"a delivered"}`,
			`{"type":"system","subtype":"init"}`,
			`{"type":"result","result":"WAITING"}`,
			`{"type":"system","subtype":"init"}`,
			`{"type":"result","result":"Keeping b."}`)
		if !slices.Equal(got, []string{"a delivered", "Keeping b."}) {
			t.Errorf("reply = %q, want every text but WAITING", got)
		}
	})

	t.Run("a wakeup's turn is not the nudge's", func(t *testing.T) {
		got := reply(t, nudged(t),
			`{"type":"command_lifecycle","state":"started"}`,
			`{"type":"system","subtype":"init"}`,
			`{"type":"result","result":"AWAKE"}`)
		if !slices.Equal(got, []string{"AWAKE"}) {
			t.Errorf("reply = %q, want the wakeup's text", got)
		}
	})
}

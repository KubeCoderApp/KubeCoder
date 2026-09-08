package headless

import (
	"encoding/json"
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

	t.Run("the delivery turn starting disarms the window", func(t *testing.T) {
		tr := newTurnTracker()
		tr.observe(obj(t, `{"type":"system","subtype":"task_started","task_id":"a","is_backgrounded":true}`))
		tr.observe(obj(t, `{"type":"system","subtype":"task_notification","task_id":"a"}`))
		tr.observe(obj(t, `{"type":"result"}`))
		tr.observe(obj(t, `{"type":"system","subtype":"init"}`))
		if tr.awaitingDelivery() {
			t.Fatal("the delivery turn has started: the stream is not silent after a result")
		}
	})
}

// TestTurnTrackerOverTheCaptures (V04, V13) is what proves the rule rather than asserting it: over
// every committed capture of the real binary, the terminal result is the stream's LAST one — the
// answer the engine reports and the point past which nothing is queued. Today's rule fired on an
// earlier result in three of the five.
func TestTurnTrackerOverTheCaptures(t *testing.T) {
	captures := []string{
		claudeshim.GoldenHeadlessSuccess,
		claudeshim.GoldenHeadlessError,
		claudeshim.GoldenHeadlessTask,
		claudeshim.GoldenHeadlessTaskMidTurn,
		claudeshim.GoldenHeadlessSubagents,
	}
	for _, name := range captures {
		t.Run(name, func(t *testing.T) {
			body, err := claudeshim.Golden(name)
			if err != nil {
				t.Fatalf("reading golden %s: %v", name, err)
			}
			tracker := newTurnTracker()
			terminalAt, lastResultAt := -1, -1
			for i, line := range splitStream(string(body)) {
				event, ok := parseObj(line)
				if !ok {
					t.Fatalf("line %d is not a stream-json event: %s", i+1, line)
				}
				if getStr(event, "type") == "result" {
					lastResultAt = i
				}
				if getStr(event, "type") == "system" && getStr(event, "subtype") == "task_started" {
					if _, carried := event["is_backgrounded"]; !carried {
						t.Errorf("task_started at event %d carries no is_backgrounded: the rule reads it", i+1)
					}
				}
				if tracker.observe(event) && terminalAt < 0 {
					terminalAt = i
				}
			}
			if terminalAt != lastResultAt {
				t.Errorf("terminal result at event %d, want the stream's last result at %d", terminalAt+1, lastResultAt+1)
			}
			if tracker.awaitingDelivery() {
				t.Error("the capture ends owing a delivery it never made")
			}
		})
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
		r.observe(obj(t, line))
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
}

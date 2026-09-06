package headless

// This file ports claude_session.py's TurnTracker and _extract_result — the terminal-vs-yield
// boundary detector and the session-id / result capture. One prompt over a stdin-open stream-json
// session emits MULTIPLE `result` events: the CLI re-invokes the model once per completed background
// task whose result it still has to hand back, and the tracker tells the genuinely-terminal result
// from those delivery boundaries so the engine reports the real answer and never closes stdin with a
// completion still queued behind it.

// task is one tracked background task, from its `task_started` to its terminal `task_notification`.
type task struct {
	// deliverable is set when this task's completion has to be handed to THIS conversation in a
	// follow-up turn of its own, so one more `result` is still to come. Two fields the stream carries
	// decide it. A backgrounded task's own tool_result was already answered at launch, so the
	// completion cannot ride on it and the CLI has to wake the model with it; a foreground task's
	// completion IS its tool_result and lands inline. And a task a sub-agent owns is delivered into
	// that sub-agent, never into the parent turn. The captured four-sub-agent turn splits its eight
	// task ids exactly that way — four dispatched Agents deliverable, each sub-agent's own Bash not —
	// and its five results are the model's own plus one delivery per Agent.
	deliverable bool

	// promised is set when a `result` passed while this task was still running. That result was
	// counted non-terminal on this task's account, so the delivery it implies is already paid for and
	// the notification must not charge for it a second time.
	promised bool
}

// turnTracker decides when a stream-json `result` event is the terminal (idle) one by counting the
// results a turn still owes: one for the model's own end of turn, plus one per deliverable task
// completion. A `result` is terminal when it errored, or when nothing is still running and the count
// has run out. A `result` that lands while the model's own work is still running is the model
// yielding — never terminal, and it promises every task running under it.
type turnTracker struct {
	// pending holds the tasks started and not yet notified; notified is every id already accounted
	// for, because the stream re-emits `task_started` for ids it has already notified and repeats a
	// `task_notification` for the same id.
	pending  map[string]*task
	notified map[string]bool

	// owed is how many `result` events are still to come, and starts at one: the model's own.
	owed int

	// lastWasResult is whether the most recent event was a `result` — half of the ambiguous end
	// awaitingDelivery reports.
	lastWasResult bool
}

func newTurnTracker() *turnTracker {
	return &turnTracker{pending: map[string]*task{}, notified: map[string]bool{}, owed: 1}
}

// observe feeds one parsed stream-json event and returns true iff it is a terminal `result`.
func (t *turnTracker) observe(obj map[string]any) bool {
	typ := getStr(obj, "type")
	sub := getStr(obj, "subtype")
	id := getStr(obj, "task_id")
	t.lastWasResult = typ == "result"

	switch {
	case typ == "system" && sub == "task_started":
		_, tracked := t.pending[id]
		if id == "" || tracked || t.notified[id] {
			return false // a re-emitted start would hold the turn open for work that is already over
		}
		t.pending[id] = &task{deliverable: getBool(obj, "is_backgrounded") && !getBool(obj, "owned_by_subagent")}

	case typ == "system" && sub == "task_notification":
		// task_notification is the terminal event for a (sub-agent or background-Bash) task;
		// task_progress is the in-flight heartbeat. An id that is not running is an untracked one, or
		// a repeat of a notification already accounted for.
		completed, tracked := t.pending[id]
		if !tracked {
			return false
		}
		delete(t.pending, id)
		t.notified[id] = true
		if completed.deliverable && !completed.promised {
			t.owed++
		}

	case typ == "result":
		if t.owed > 0 {
			t.owed--
		}
		if getBool(obj, "is_error") {
			return true // an errored turn is over: nothing running or queued outlives it
		}
		if len(t.pending) > 0 {
			// The model ended its turn with its own work still running. The CLI wakes it when that
			// work finishes, and this result's non-terminality is that wake-up's account.
			for _, running := range t.pending {
				running.promised = true
			}
			return false
		}
		return t.owed == 0
	}
	return false
}

// awaitingDelivery reports the one ambiguous end a turn can reach: the last event was a `result`,
// nothing is still running, and the CLI still owes a completion it has not delivered. Every other
// hold has live work behind it — a task still running heartbeats `task_progress` into this stream —
// so this is the only state the engine's quiet window may resolve.
func (t *turnTracker) awaitingDelivery() bool {
	return t.lastWasResult && t.owed > 0 && len(t.pending) == 0
}

// extractSessionID returns the stream-json session id an init or result event carries (empty when
// the event carries none), so the engine captures it for `--resume` continuity.
func extractSessionID(obj map[string]any) string {
	switch getStr(obj, "type") {
	case "result":
		return getStr(obj, "session_id")
	case "system":
		if getStr(obj, "subtype") == "init" {
			return getStr(obj, "session_id")
		}
	}
	return ""
}

// extractResult returns (resultText, isError, true) when obj is a `result` event, else ("", false,
// false). The engine keeps the LAST result values it sees, so a terminal result overwrites the
// background-yield ones.
func extractResult(obj map[string]any) (string, bool, bool) {
	if getStr(obj, "type") == "result" {
		return getStr(obj, "result"), getBool(obj, "is_error"), true
	}
	return "", false, false
}

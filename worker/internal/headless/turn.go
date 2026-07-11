package headless

// This file ports claude_session.py's TurnTracker and _extract_result — the terminal-vs-yield
// boundary detector and the session-id / result capture. One prompt over a stdin-open stream-json
// session emits MULTIPLE `result` events (the harness re-invokes the model each time a backgrounded
// sub-agent / Bash finishes); the tracker tells the genuinely-terminal result from those
// background-yield boundaries so the engine reports the real answer, not the first yield.

// turnTracker decides when a stream-json `result` event is the terminal (idle) one by accounting for
// outstanding background work: a task_started adds its id, its terminal task_notification removes it,
// and a `result` is terminal only when it errored OR nothing is still pending. An inline sub-agent
// starts and notifies within the same turn, so its id is already cleared by the time that turn's
// `result` arrives — correctly terminal.
type turnTracker struct {
	pending map[string]bool
}

func newTurnTracker() *turnTracker {
	return &turnTracker{pending: map[string]bool{}}
}

// observe feeds one parsed stream-json event and returns true iff it is a terminal `result`.
func (t *turnTracker) observe(obj map[string]any) bool {
	typ := getStr(obj, "type")
	sub := getStr(obj, "subtype")
	switch {
	case typ == "system" && sub == "task_started":
		if tid := getStr(obj, "task_id"); tid != "" {
			t.pending[tid] = true
		}
	case typ == "system" && sub == "task_notification":
		// task_notification is the terminal event for a (sub-agent or background-Bash) task;
		// task_progress is the in-flight heartbeat.
		if tid := getStr(obj, "task_id"); tid != "" {
			delete(t.pending, tid)
		}
	case typ == "result":
		return getBool(obj, "is_error") || len(t.pending) == 0
	}
	return false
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

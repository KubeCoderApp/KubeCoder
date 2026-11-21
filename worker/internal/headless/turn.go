package headless

import "strings"

// This file ports claude_session.py's TurnTracker and _extract_result — the terminal-vs-yield
// boundary detector and the session-id / result capture. One prompt over a stdin-open stream-json
// session emits MULTIPLE `result` events: the CLI re-invokes the model once per completed background
// task whose result it still has to hand back, and the tracker tells the genuinely-terminal result
// from those delivery boundaries so the engine reports the real answer and never closes stdin with a
// completion still queued behind it.

// turnTracker decides when a stream-json `result` event is the terminal (idle) one by counting the
// results a turn still owes: one for the model's own end of turn, plus one per deliverable task
// completion. A `result` is terminal when it errored, or when nothing is still running and the count
// has run out. A `result` that lands while the model's own work is still running is the model
// yielding, never terminal.
type turnTracker struct {
	// pending holds the tasks started and not yet notified. Whether a task's completion has to be
	// handed to THIS conversation in a follow-up turn of its own is task.deliverable. The captured
	// four-sub-agent turn splits its eight task ids that way — four dispatched Agents deliverable,
	// each sub-agent's own Bash not — and its five results are the model's own plus one delivery per
	// Agent.
	pending map[string]task

	// started is every tracked id in `task_started` order, the order a nudge names tasks in.
	started []string

	// notified is every id already accounted for, as the task last ran. The stream emits
	// `task_started` again for an id it has already notified — a resume does — and repeats a
	// `task_notification` for the same id; only a resume's result re-opens one (resume).
	notified map[string]task

	// owed is how many `result` events are still to come, and starts at one: the model's own.
	owed int

	// betweenTurns is whether a `result` has landed and no turn has opened since — half of the
	// ambiguous end awaitingDelivery reports.
	betweenTurns bool

	// nudged is set once the worker has written a nudge into this send's stdin.
	nudged bool

	// nudgeQueued is a nudge written with no turn opened since.
	nudgeQueued bool

	// nudgeTurn is whether the turn under way is known to be the nudge's own: the first to open after
	// the nudge was written, on `system`/`init`, with nothing owed but the nudge. A wakeup's turn opens
	// on `command_lifecycle`, and a turn opening with a delivery or a message owed may be that one's.
	// A message written into the nudge's turn ends it being the nudge's (message).
	nudgeTurn bool
}

// task is what the stream has said about one running task.
type task struct {
	// description is the model's own label for the call, from `task_started`.
	description string

	// backgrounded is set by `task_started`, or later by the `task_updated` that moves a running
	// foreground task to the background (a Bash call that hit its timeout).
	backgrounded    bool
	ownedBySubagent bool

	// resumedBy is the tool_use_id of the SendMessage call that resumed the task. The resumed run's
	// own `task_notification` carries it, so a notification carrying any other is an earlier run's and
	// does not end this one.
	resumedBy string

	// named is set once a nudge has named the task; no later nudge names it again.
	named bool
}

// deliverable reports whether the task's completion owes this conversation a delivery turn. A
// backgrounded task's own tool_result was already answered, so the completion cannot ride on it and
// the CLI has to wake the model with it; a foreground task's completion IS its tool_result and lands
// inline. And a task a sub-agent owns is delivered into that sub-agent, never into the parent turn.
func (k task) deliverable() bool { return k.backgrounded && !k.ownedBySubagent }

func newTurnTracker() *turnTracker {
	return &turnTracker{pending: map[string]task{}, notified: map[string]task{}, owed: 1}
}

// observe feeds one parsed stream-json event and returns true iff it is a terminal `result`.
func (t *turnTracker) observe(obj map[string]any) bool {
	typ := getStr(obj, "type")
	sub := getStr(obj, "subtype")
	id := getStr(obj, "task_id")
	if opensTurn(typ, sub, obj) {
		if t.betweenTurns {
			t.nudgeTurn = t.nudgeQueued && typ == "system" && sub == "init" && t.owed == 1
			t.nudgeQueued = false
		}
		t.betweenTurns = false
	}

	switch {
	case typ == "system" && sub == "task_started":
		_, tracked := t.pending[id]
		_, done := t.notified[id]
		if id == "" || tracked || done {
			return false // a re-emitted start would hold the turn open for work that is already over
		}
		t.pending[id] = task{
			description:     getStr(obj, "description"),
			backgrounded:    getBool(obj, "is_backgrounded"),
			ownedBySubagent: getBool(obj, "owned_by_subagent"),
		}
		t.started = append(t.started, id)

	case typ == "system" && sub == "task_updated":
		// Only the move to the background is read: a task deliverable once stays deliverable, so no
		// patch can take back a delivery the CLI will run.
		k, tracked := t.pending[id]
		if tracked && getBool(getMap(obj, "patch"), "is_backgrounded") {
			k.backgrounded = true
			t.pending[id] = k
		}

	case typ == "system" && sub == "task_notification":
		// task_notification is the terminal event for a (sub-agent or background-Bash) task;
		// task_progress is the in-flight heartbeat. An id that is not running is an untracked one, or
		// a repeat of a notification already accounted for. The notification's `status` is not read:
		// a `stopped` task can still be followed by a delivery turn, and a delivery charged that never
		// comes is released by the quiet window, where one not charged closes stdin with it queued.
		k, tracked := t.pending[id]
		if !tracked {
			return false
		}
		if k.resumedBy != "" && getStr(obj, "tool_use_id") != k.resumedBy {
			// An earlier run's notification leaves the resumed run running. The first one an id gets
			// is still that run's completion, and owes its delivery.
			if _, done := t.notified[id]; !done {
				t.notified[id] = k
				if k.deliverable() {
					t.owed++
				}
			}
			return false
		}
		delete(t.pending, id)
		t.notified[id] = k
		if k.deliverable() {
			t.owed++
		}

	case typ == "user":
		t.resume(obj)

	case typ == "result":
		t.betweenTurns = true
		t.nudgeTurn = false
		if t.owed > 0 {
			t.owed--
		}
		if getBool(obj, "is_error") {
			return true // an errored turn is over: nothing running or queued outlives it
		}
		if len(t.pending) > 0 {
			// The model ended its turn with its own work still running: a yield, never the end. The
			// CLI wakes the model once per completion, and each of those wake-ups is charged when its
			// own task is notified — so a completion queued after this result is counted exactly as
			// one queued before it, and N tasks running here owe N delivery turns.
			return false
		}
		return t.owed == 0
	}
	return false
}

// resume re-opens the agent a top-level tool result reports as resumed — the result of a SendMessage
// that woke a stopped agent — as a running task until its resumed run's own notification. The result
// is the signal, not SendMessage's `to`, which may name the agent rather than carry its id, and not
// the `task_started` the resume emits, which the stream also emits for work already over. The
// resumed agent's completion is delivered into this conversation like a dispatched one's.
func (t *turnTracker) resume(obj map[string]any) {
	id := getStr(getMap(obj, "tool_use_result"), "resumedAgentId")
	if id == "" || getStr(obj, "parent_tool_use_id") != "" {
		return // no resume, or a sub-agent's own
	}
	k, running := t.pending[id]
	if !running {
		last, seen := t.notified[id]
		if !seen {
			t.started = append(t.started, id)
		}
		k = task{description: last.description}
	}
	k.backgrounded, k.ownedBySubagent = true, false
	k.resumedBy = toolResultID(obj)
	t.pending[id] = k
}

// toolResultID returns the tool_use_id of a user event's tool_result block.
func toolResultID(obj map[string]any) string {
	for _, block := range getSlice(getMap(obj, "message"), "content") {
		if b, ok := block.(map[string]any); ok && getStr(b, "type") == "tool_result" {
			return getStr(b, "tool_use_id")
		}
	}
	return ""
}

// awaitingDelivery reports the one ambiguous end a turn can reach: a `result` has landed and no turn
// has opened since, nothing is still running, and a `result` is still owed — for a completion the CLI
// has not delivered, or for a message the running turn took in, which no result pays. Every other
// hold has live work behind it — a task still running heartbeats `task_progress` into this stream —
// so this is the only state the engine's quiet window may resolve.
func (t *turnTracker) awaitingDelivery() bool {
	return t.betweenTurns && t.owed > 0 && len(t.pending) == 0
}

// nudgeDue reports that a `result` has landed, no turn has opened since, and a task no nudge has
// named is still running: the state whose silence the engine's nudge timer measures.
func (t *turnTracker) nudgeDue() bool {
	return t.betweenTurns && len(t.unnamed()) > 0
}

// unnamed is the running tasks no nudge has named, in start order.
func (t *turnTracker) unnamed() []string {
	var ids []string
	for _, id := range t.started {
		if k, running := t.pending[id]; running && !k.named {
			ids = append(ids, id)
		}
	}
	return ids
}

// nudge records the worker's nudge and returns the tasks it names: every running task no earlier
// nudge named. The nudge's turn is charged like a delivery, so its result never pays for a
// completion notified inside it; where the CLI folds the nudge into a turn already starting, that
// charge is never paid and the quiet window releases it.
func (t *turnTracker) nudge() []namedTask {
	var named []namedTask
	for _, id := range t.unnamed() {
		k := t.pending[id]
		k.named = true
		t.pending[id] = k
		named = append(named, namedTask{id: id, description: k.description})
	}
	t.owed++
	t.nudged = true
	t.nudgeQueued = true
	return named
}

// message records a sender's message written into the turn's open stdin and charges the turn one
// more `result` for it. Written while a turn is under way, the CLI takes it into that turn, and no
// result pays the charge: the quiet window releases it. Written after the turn's last tool result,
// the CLI runs a turn of its own for it, whose result pays it. The model's answer lands in the result
// of the turn that takes it in, so from the write on the turn under way is not the nudge's.
func (t *turnTracker) message() {
	t.owed++
	t.nudgeTurn = false
}

// omitsFromReply reports whether a `result` event's text stays out of the send's reply as part of
// the worker's own exchange with the session: the result closes the turn known to be the nudge's, or
// a nudge has been written and the result's whole text is WAITING. Where the stream cannot tell the
// nudge's turn from a delivery's, the text is kept, because a delivery's text dropped is part of the
// answer lost. Judged before observe is fed the same event, which ends the nudge's turn.
func (t *turnTracker) omitsFromReply(obj map[string]any) bool {
	if getStr(obj, "type") != "result" {
		return false
	}
	return t.nudgeTurn || (t.nudged && strings.TrimSpace(getStr(obj, "result")) == nudgeWaiting)
}

// rawKeep is what the raw file does with one stdout line.
type rawKeep int

const (
	rawOmitted rawKeep = iota
	rawKept
	// rawKeptNudge keeps the line and tags its frame RawTagNudge.
	rawKeptNudge
)

// observeLine feeds one stdout line to the tracker — obj its parse, nil for a line that is not a
// stream-json event — and returns whether it is a terminal `result` and what the raw file does with
// it. The raw file leaves out the main thread's lines of the turn known to be the nudge's, decided
// by position alone: from the opener at which observe identifies that turn up to the `result` at
// which observe ends it, or up to a message written into it. That `result` it keeps, tagged, and
// inside the span it keeps what keptInNudgeTurn names.
func (t *turnTracker) observeLine(obj map[string]any) (terminal bool, raw rawKeep) {
	if obj == nil {
		if t.nudgeTurn {
			return false, rawOmitted
		}
		return false, rawKept
	}
	inNudgeTurn := t.nudgeTurn
	terminal = t.observe(obj)
	switch {
	case !inNudgeTurn && !t.nudgeTurn:
		return terminal, rawKept
	case inNudgeTurn && getStr(obj, "type") == "result":
		return terminal, rawKeptNudge
	case keptInNudgeTurn(obj):
		return terminal, rawKept
	}
	return terminal, rawOmitted
}

// taskNotices are the `system` subtypes that report a task's state.
var taskNotices = map[string]bool{
	"task_started":             true,
	"task_progress":            true,
	"task_updated":             true,
	"task_notification":        true,
	"background_tasks_changed": true,
}

// keptInNudgeTurn reports a line of the nudge's own turn, short of its `result`, the raw file still
// keeps: a task-status notice, without which a reader would show a task the nudge stopped as
// running for good, or a background sub-agent's own line — one carrying its `parent_tool_use_id` —
// which is that sub-agent's transcript, not the nudge's exchange.
func keptInNudgeTurn(obj map[string]any) bool {
	if getStr(obj, "parent_tool_use_id") != "" {
		return true
	}
	return getStr(obj, "type") == "system" && taskNotices[getStr(obj, "subtype")]
}

// opensTurn reports an event that shows a turn under way: its opener — `system`/`init`, or the
// `command_lifecycle` with `state: started` a wakeup's turn emits ahead of its `init` — or one of the
// conversation's own messages. Bookkeeping trails a `result` (`task_updated`,
// `background_tasks_changed`, `rate_limit_event`, the `command_lifecycle` with `state: completed`
// that closes a wakeup's turn), and an event of a type not named here counts as bookkeeping: one
// that disarmed the quiet window would leave a delivery charged that never comes holding the turn
// open for good.
func opensTurn(typ, sub string, obj map[string]any) bool {
	switch typ {
	case "assistant", "user", "stream_event":
		return true
	case "system":
		return sub == "init"
	case "command_lifecycle":
		return getStr(obj, "state") == "started"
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
// false). A turn emits one per background-yield boundary plus the model's own; turnResult decides
// what the turn record keeps of them.
func extractResult(obj map[string]any) (string, bool, bool) {
	if getStr(obj, "type") == "result" {
		return getStr(obj, "result"), getBool(obj, "is_error"), true
	}
	return "", false, false
}

// resultSeparator joins the texts of a turn's `result` events into its one reply.
const resultSeparator = "\n\n"

// turnResult accumulates a turn's `result` events into the reply its turn record carries: every
// text, in stream order, separated by a blank line, less the worker's own exchange with the session
// (turnTracker.omitsFromReply). A turn that backgrounds work spans several results, and each one's
// text is the model's answer to a driver — a close-out written by an earlier one is lost if the last
// overwrites it. The error flag is the last result's alone: it reports how the turn ended.
type turnResult struct {
	texts   []string
	isError bool
}

// observe records obj when it is a `result` event, ignoring every other event. An empty text, or an
// omitted one, contributes nothing, so the join never opens or closes on a separator; the error
// flag is recorded either way.
func (r *turnResult) observe(obj map[string]any, omit bool) {
	text, isError, isResult := extractResult(obj)
	if !isResult {
		return
	}
	if text != "" && !omit {
		r.texts = append(r.texts, text)
	}
	r.isError = isError
}

// empty reports that no result carried text.
func (r *turnResult) empty() bool { return len(r.texts) == 0 }

// text is the turn's reply: every result's text, in order.
func (r *turnResult) text() string { return strings.Join(r.texts, resultSeparator) }

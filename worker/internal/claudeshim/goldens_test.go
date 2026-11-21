package claudeshim

import (
	"math"
	"strings"
	"testing"
)

// The turn-accounting captures record an ordering rather than a shape: where a turn's `result`
// events fall against the background work's task bookkeeping, a wakeup's lifecycle and the answer to
// a nudge. A re-capture in which the model answered inline, waited for the task when it was told not
// to, dispatched fewer sub-agents than it was asked for or answered the nudge the other way would
// land a golden that no longer shows what it was taken to show, and the tests reading it would go
// quietly vacuous. goldens/capture.sh refuses such a run at capture time; this holds the same of the
// committed bytes.

// taskEvent is one task-bookkeeping event: where it falls in the stream, the task it names, the tool
// call it answers for, its status, and the two flags that decide whose conversation the task's
// completion is delivered into.
type taskEvent struct {
	at            int
	id            string
	use           string
	kind          string
	status        string
	backgrounded  bool
	subagentOwned bool
}

// marker is one other event an ordering reads: a command_lifecycle by its state, or an assistant
// tool call by its tool name and the task_id its input names.
type marker struct {
	at     int
	label  string
	taskID string
}

// recordBool reads a bool field off a decoded record, or false when it is absent or another type.
func recordBool(record map[string]any, key string) bool {
	value, _ := record[key].(bool)
	return value
}

// captureShape is a capture's task bookkeeping and the positions of its `result`, `init`,
// `command_lifecycle` and tool-call events. moved holds the task_updated patches that move a task to
// the background.
type captureShape struct {
	started    []taskEvent
	notified   []taskEvent
	progress   []taskEvent
	moved      []taskEvent
	inits      []taskEvent
	results    []int
	texts      map[int]string
	lifecycles []marker
	toolUses   []marker
}

func readCaptureShape(t *testing.T, name string) captureShape {
	t.Helper()
	records, err := goldenRecords(name)
	if err != nil {
		t.Fatalf("reading golden %s: %v", name, err)
	}
	shape := captureShape{texts: map[int]string{}}
	for at, record := range records {
		event := taskEvent{
			at:            at,
			id:            recordString(record, "task_id"),
			use:           recordString(record, "tool_use_id"),
			kind:          recordString(record, "task_type"),
			status:        recordString(record, "status"),
			backgrounded:  recordBool(record, "is_backgrounded"),
			subagentOwned: recordBool(record, "owned_by_subagent"),
		}
		switch recordString(record, "type") {
		case "result":
			shape.results = append(shape.results, at)
			shape.texts[at] = recordString(record, "result")
		case "command_lifecycle":
			shape.lifecycles = append(shape.lifecycles, marker{at: at, label: recordString(record, "state")})
		case "assistant":
			for _, block := range messageBlocks(record) {
				call, ok := block.(map[string]any)
				if !ok || recordString(call, "type") != "tool_use" {
					continue
				}
				input, _ := call["input"].(map[string]any)
				shape.toolUses = append(shape.toolUses, marker{at: at, label: recordString(call, "name"), taskID: recordString(input, "task_id")})
			}
		case "system":
			switch recordString(record, "subtype") {
			case "task_started":
				shape.started = append(shape.started, event)
			case "task_notification":
				shape.notified = append(shape.notified, event)
			case "task_progress":
				shape.progress = append(shape.progress, event)
			case "task_updated":
				if patch, _ := record["patch"].(map[string]any); recordBool(patch, "is_backgrounded") {
					shape.moved = append(shape.moved, event)
				}
			case "init":
				shape.inits = append(shape.inits, event)
			}
		}
	}
	if len(shape.results) == 0 {
		t.Fatalf("%s carries no result event", name)
	}
	return shape
}

// requireSecondTurn fails a capture in which the CLI ran no turn after the model's own result.
func requireSecondTurn(t *testing.T, name string, shape captureShape) {
	t.Helper()
	if len(shape.results) < 2 {
		t.Fatalf("%s carries %d result events: the CLI ran no turn after the model's own", name, len(shape.results))
	}
}

// before and after split a capture's task events around one stream position.
func before(events []taskEvent, at int) []taskEvent {
	var found []taskEvent
	for _, event := range events {
		if event.at < at {
			found = append(found, event)
		}
	}
	return found
}

func after(events []taskEvent, at int) []taskEvent {
	var found []taskEvent
	for _, event := range events {
		if event.at > at {
			found = append(found, event)
		}
	}
	return found
}

// ofTask keeps the events naming one task, withStatus those carrying one status.
func ofTask(events []taskEvent, id string) []taskEvent {
	var found []taskEvent
	for _, event := range events {
		if event.id == id {
			found = append(found, event)
		}
	}
	return found
}

func withStatus(events []taskEvent, status string) []taskEvent {
	var found []taskEvent
	for _, event := range events {
		if event.status == status {
			found = append(found, event)
		}
	}
	return found
}

// between keeps the markers of one label strictly between two stream positions.
func between(markers []marker, label string, from, to int) []marker {
	var found []marker
	for _, m := range markers {
		if m.label == label && m.at > from && m.at < to {
			found = append(found, m)
		}
	}
	return found
}

// resultsAfter lists the results past one stream position.
func resultsAfter(shape captureShape, at int) []int {
	var found []int
	for _, result := range shape.results {
		if result > at {
			found = append(found, result)
		}
	}
	return found
}

// movedTask returns the task a Bash call past its timeout became: started in the foreground, moved
// to the background by task_updated, both inside the turn, and still running at the turn's result.
func movedTask(t *testing.T, shape captureShape) string {
	t.Helper()
	first := shape.results[0]
	for _, start := range before(shape.started, first) {
		if start.backgrounded || len(ofTask(after(before(shape.moved, first), start.at), start.id)) == 0 {
			continue
		}
		if len(ofTask(before(shape.notified, first), start.id)) != 0 {
			t.Fatalf("moved task %s finished inside the turn: it did not outlive the turn", start.id)
		}
		return start.id
	}
	t.Fatal("no task started in the foreground and moved to the background inside the turn: no Bash call timed out")
	return ""
}

// TestCapturedTaskStreamsHoldTheirOrdering asserts each turn-accounting capture still orders its
// events the way the scenario that took it exists to record.
func TestCapturedTaskStreamsHoldTheirOrdering(t *testing.T) {
	t.Run("the completion outlives the turn", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessTask)
		requireSecondTurn(t, GoldenHeadlessTask, shape)
		first := shape.results[0]
		if len(before(shape.started, first)) == 0 {
			t.Error("no task_started before the turn's first result: the model answered inline")
		}
		if len(after(shape.notified, first)) == 0 {
			t.Error("no task_notification after the turn's first result: the task did not outlive the turn")
		}
	})

	t.Run("the completion is delivered mid-turn", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessTaskMidTurn)
		requireSecondTurn(t, GoldenHeadlessTaskMidTurn, shape)
		first := shape.results[0]
		if len(before(shape.started, first)) == 0 {
			t.Error("no task_started before the turn's first result: the model answered inline")
		}
		if len(before(shape.notified, first)) == 0 {
			t.Error("no task_notification before the turn's first result: the model waited instead of working on")
		}
	})

	t.Run("the completion is absorbed by the running turn", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessTaskAbsorbed)
		first := shape.results[0]
		var background []taskEvent
		for _, event := range before(shape.started, first) {
			if event.backgrounded && !event.subagentOwned {
				background = append(background, event)
			}
		}
		if len(background) == 0 {
			t.Fatal("no background task started inside the turn")
		}
		for _, task := range background {
			if len(ofTask(before(shape.notified, first), task.id)) == 0 {
				t.Errorf("background task %s not notified inside the turn", task.id)
			}
		}
		// What sets it apart from the mid-turn capture, whose notification reads the same.
		if len(shape.results) != 1 {
			t.Errorf("%d results: the CLI ran a delivery turn, so the completion was not absorbed", len(shape.results))
		}
	})

	t.Run("a timed-out Bash call moved to the background", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessTaskMoved)
		requireSecondTurn(t, GoldenHeadlessTaskMoved, shape)
		id := movedTask(t, shape)
		done := withStatus(ofTask(after(shape.notified, shape.results[0]), id), "completed")
		if len(done) == 0 {
			t.Fatal("the moved task never completed after the turn's first result")
		}
		if len(resultsAfter(shape, done[0].at)) == 0 {
			t.Error("no result after the moved task's notification: the CLI ran no delivery turn for it")
		}
	})

	t.Run("a ScheduleWakeup fires a turn of its own", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessWakeup)
		requireSecondTurn(t, GoldenHeadlessWakeup, shape)
		first, last := shape.results[0], shape.results[len(shape.results)-1]
		if len(between(shape.toolUses, "ScheduleWakeup", -1, first)) == 0 {
			t.Error("no ScheduleWakeup call inside the turn")
		}
		if len(between(shape.lifecycles, "started", first, shape.results[1])) == 0 {
			t.Error("no command_lifecycle started between the turn's result and the next: the next turn was no wakeup")
		}
		// The event that trails a result and once disarmed the quiet window.
		if len(between(shape.lifecycles, "completed", last, math.MaxInt)) == 0 {
			t.Error("no command_lifecycle completed after the wakeup turn's result")
		}
	})

	t.Run("the nudge answered with TaskStop", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessNudgeTaskStop)
		requireSecondTurn(t, GoldenHeadlessNudgeTaskStop, shape)
		id := movedTask(t, shape)
		stop := -1
		for _, call := range between(shape.toolUses, "TaskStop", shape.results[0], math.MaxInt) {
			if call.taskID == id {
				stop = call.at
				break
			}
		}
		if stop < 0 {
			t.Fatal("no TaskStop of the moved task after the turn's first result: the model kept it")
		}
		stopped := withStatus(ofTask(after(shape.notified, stop), id), "stopped")
		if len(stopped) == 0 {
			t.Fatal("the moved task was never notified stopped after the model's TaskStop")
		}
		if len(resultsAfter(shape, stopped[0].at)) == 0 {
			t.Error("no result after the stopped notification: the nudge turn never ended")
		}
	})

	t.Run("the nudge answered WAITING", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessNudgeWaiting)
		requireSecondTurn(t, GoldenHeadlessNudgeWaiting, shape)
		id := movedTask(t, shape)
		if len(between(shape.toolUses, "TaskStop", -1, math.MaxInt)) != 0 {
			t.Fatal("the model called TaskStop rather than keeping its task")
		}
		waiting := -1
		for _, at := range shape.results[1:] {
			if strings.TrimSpace(shape.texts[at]) == "WAITING" {
				waiting = at
				break
			}
		}
		if waiting < 0 {
			t.Fatal("no result after the turn's first reads WAITING")
		}
		done := withStatus(ofTask(after(shape.notified, waiting), id), "completed")
		if len(done) == 0 {
			t.Fatal("the kept task never completed after the WAITING reply")
		}
		if len(resultsAfter(shape, done[0].at)) == 0 {
			t.Error("no result after the kept task's notification: the CLI ran no delivery turn for it")
		}
	})

	t.Run("four sub-agents dispatched at once", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessSubagents)
		requireSecondTurn(t, GoldenHeadlessSubagents, shape)
		first := shape.results[0]

		dispatched := map[string]bool{}
		for _, event := range before(shape.started, first) {
			if event.kind == "local_agent" && event.id != "" {
				dispatched[event.id] = true
			}
		}
		if len(dispatched) < 4 {
			t.Errorf("%d Agent sub-agents dispatched in the turn, want 4", len(dispatched))
		}

		// The heartbeat is what makes a working turn distinguishable from a silent one.
		if len(before(shape.progress, first)) == 0 {
			t.Error("no task_progress inside the turn: a turn with sub-agents in flight would read as silent")
		}

		// The split the turn rule reads: the dispatched Agents are backgrounded and the parent's own, so
		// each owes the parent a delivery turn; the Bash calls the sub-agents make are theirs, and are
		// delivered into them. A capture whose tasks lost either flag would read as one undivided set.
		var parentOwned, subagentOwned int
		for _, event := range before(shape.started, first) {
			switch {
			case event.backgrounded && !event.subagentOwned:
				parentOwned++
			case event.subagentOwned:
				subagentOwned++
			}
		}
		if parentOwned != 4 {
			t.Errorf("%d backgrounded tasks the turn itself owns, want the 4 dispatched Agents", parentOwned)
		}
		if subagentOwned == 0 {
			t.Error("no sub-agent-owned task in the turn: the parent's tasks are indistinguishable from theirs")
		}

		delivered := map[string]bool{}
		for _, event := range before(shape.notified, first) {
			delivered[event.id] = true
		}
		for id := range dispatched {
			if !delivered[id] {
				t.Errorf("sub-agent %s was never notified inside the turn", id)
			}
		}

		// `system`/`init` does not mark the delivery boundaries, so a rule that resets its pending
		// set there reads this stream as terminal at the turn's own result and reaps the four
		// deliveries that follow. Both halves of that are properties of these bytes.
		if len(after(before(shape.inits, shape.results[1]), first)) != 0 {
			t.Error("a system/init separates the turn's own result from the first delivery: init reads as a delivery boundary")
		}
		if len(after(before(shape.inits, first), shape.inits[0].at)) == 0 {
			t.Error("no system/init inside the turn: a reset on init would not fire before the turn's own result")
		}
	})

	// Two background sub-agents, each notified and then resumed by the session's own
	// SendMessage — alpha addressed by its agentId, bravo by its name — whose result names the agent it
	// resumed. The resumed run notifies under the SendMessage's tool_use_id, after the model has ended
	// a turn on it, and its completion is delivered in a turn of its own.
	t.Run("sub-agents resumed by agentId and by name", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessSubagentsResumed)
		requireSecondTurn(t, GoldenHeadlessSubagentsResumed, shape)
		calls, results := sessionToolCalls(t, GoldenHeadlessSubagentsResumed)

		agentIDs := map[string]string{}
		for use, call := range calls {
			if call.tool == "Agent" {
				agentIDs[recordString(call.input, "name")] = recordString(results[use].payload, "agentId")
			}
		}
		for _, want := range []struct{ name, by string }{{"alpha", "agentId"}, {"bravo", "name"}} {
			agentID := agentIDs[want.name]
			if agentID == "" {
				t.Errorf("no background agent launched under the name %s", want.name)
				continue
			}
			address := want.name
			if want.by == "agentId" {
				address = agentID
			}
			send, found := "", false
			for use, call := range calls {
				if call.tool == "SendMessage" && recordString(call.input, "to") == address && (!found || call.at < calls[send].at) {
					send, found = use, true
				}
			}
			if !found {
				t.Errorf("no SendMessage addressed %s by its %s", want.name, want.by)
				continue
			}
			if len(ofTask(before(shape.notified, calls[send].at), agentID)) == 0 {
				t.Errorf("%s was sent to before it was notified: the send resumed nothing", want.name)
			}
			resumed := results[send]
			if got := recordString(resumed.payload, "resumedAgentId"); got != agentID {
				t.Errorf("the SendMessage to %s reports resuming %q, want %s", address, got, agentID)
				continue
			}
			var again []taskEvent
			for _, event := range withStatus(ofTask(after(shape.notified, resumed.at), agentID), "completed") {
				if event.use == send {
					again = append(again, event)
				}
			}
			if len(again) == 0 {
				t.Errorf("%s's resumed run never notified completed under the SendMessage's tool_use_id", want.name)
				continue
			}
			yielded := false
			for _, result := range shape.results {
				yielded = yielded || (result > resumed.at && result < again[0].at)
			}
			if !yielded {
				t.Errorf("no result between %s's resume and its resumed completion: the model waited for it", want.name)
			}
			if len(resultsAfter(shape, again[0].at)) == 0 {
				t.Errorf("no result after %s's resumed completion: the CLI ran no delivery turn for it", want.name)
			}
		}
	})
}

// toolCall is one tool call the session itself made, and toolResult the structured result its
// tool_result record carries.
type toolCall struct {
	at    int
	tool  string
	input map[string]any
}

type toolResult struct {
	at      int
	payload map[string]any
}

// sessionToolCalls returns a capture's top-level tool calls and their results, by tool_use_id. A
// sub-agent's own records carry the parent_tool_use_id of the Agent call that launched it.
func sessionToolCalls(t *testing.T, name string) (map[string]toolCall, map[string]toolResult) {
	t.Helper()
	records, err := goldenRecords(name)
	if err != nil {
		t.Fatalf("reading golden %s: %v", name, err)
	}
	calls, results := map[string]toolCall{}, map[string]toolResult{}
	for at, record := range records {
		if recordString(record, "parent_tool_use_id") != "" {
			continue
		}
		for _, block := range messageBlocks(record) {
			typed, ok := block.(map[string]any)
			if !ok {
				continue
			}
			switch recordString(typed, "type") {
			case "tool_use":
				input, _ := typed["input"].(map[string]any)
				calls[recordString(typed, "id")] = toolCall{at: at, tool: recordString(typed, "name"), input: input}
			case "tool_result":
				payload, _ := record["tool_use_result"].(map[string]any)
				results[recordString(typed, "tool_use_id")] = toolResult{at: at, payload: payload}
			}
		}
	}
	return calls, results
}

// The captures of a marked message record how the binary took it in: into the running turn as its
// user's own, or, once no tool result was left in the turn, in a turn of its own. Stdout says nothing
// about a written message, so the absorbed capture's transcript is held to its record of it as well.
// goldens/capture.sh refuses a run that took the message in otherwise; this holds the same of the
// committed bytes.

// capturedMessage is the marked message capture.sh's drive.py writes into the running turn, and
// capturedMarker the word it asks the reply to carry.
const (
	capturedMessage = "Please also include the word BANANA in your final reply."
	capturedMarker  = "BANANA"
)

// onlyToolResults reports whether a user record carries tool results and nothing else.
func onlyToolResults(record map[string]any) bool {
	blocks := messageBlocks(record)
	for _, block := range blocks {
		if typed, ok := block.(map[string]any); !ok || recordString(typed, "type") != "tool_result" {
			return false
		}
	}
	return len(blocks) > 0
}

// TestCapturedMessageStreamsHoldTheirShape asserts each marked-message capture still shows the
// message taken in the way the scenario that took it exists to record.
func TestCapturedMessageStreamsHoldTheirShape(t *testing.T) {
	t.Run("a marked message written during a tool call is taken into the running turn", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessMessageAbsorbed)
		if len(shape.results) != 1 {
			t.Errorf("%d results: the CLI ran a turn of its own for the message", len(shape.results))
		}
		first := shape.results[0]
		if len(between(shape.toolUses, "Bash", -1, first)) == 0 {
			t.Error("no Bash call inside the turn: no tool result for the running turn to take the message in at")
		}
		if !strings.Contains(shape.texts[first], capturedMarker) {
			t.Errorf("the turn's reply %q carries no %s: the model did not act on the message", shape.texts[first], capturedMarker)
		}

		stream, err := goldenRecords(GoldenHeadlessMessageAbsorbed)
		if err != nil {
			t.Fatalf("reading golden %s: %v", GoldenHeadlessMessageAbsorbed, err)
		}
		for at, record := range stream {
			if recordString(record, "type") == "user" && recordString(record, "parent_tool_use_id") == "" && !onlyToolResults(record) {
				t.Errorf("line %d is a user record that is no tool result: the stream echoed a written message", at)
			}
		}

		transcript, err := goldenRecords(GoldenTranscriptMessageAbsorbed)
		if err != nil {
			t.Fatalf("reading golden %s: %v", GoldenTranscriptMessageAbsorbed, err)
		}
		sessionID := recordString(stream[0], "session_id")
		var queued, removed bool
		for _, record := range transcript {
			if got := recordString(record, "sessionId"); got != "" && got != sessionID {
				t.Fatalf("a transcript record names session %s, the stream's is %s: the transcript is another run's", got, sessionID)
			}
			switch recordString(record, "type") {
			case "attachment":
				attachment, _ := record["attachment"].(map[string]any)
				if recordString(attachment, "type") != "queued_command" || recordString(attachment, "prompt") != capturedMessage {
					continue
				}
				origin, _ := attachment["origin"].(map[string]any)
				queued = queued || (recordString(origin, "kind") == "human" && recordBool(attachment, "humanTurn"))
			case "queue-operation":
				removed = removed || (recordString(record, "operation") == "remove" &&
					recordString(record, "reason") == "absorbed_mid_turn" && recordString(record, "content") == capturedMessage)
			}
		}
		if !queued {
			t.Error("no queued_command of the message with origin human and humanTurn true: the binary did not take it in as its user's own")
		}
		if !removed {
			t.Error("the message is never removed from the queue as absorbed_mid_turn: the running turn did not take it in")
		}
	})

	t.Run("a marked message too late for the turn gets a turn of its own", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessMessageLate)
		requireSecondTurn(t, GoldenHeadlessMessageLate, shape)
		first, second := shape.results[0], shape.results[1]
		for _, call := range shape.toolUses {
			if call.at < first {
				t.Errorf("a %s call inside the turn: its result could have taken the message in", call.label)
			}
		}
		if len(after(before(shape.inits, second), first)) == 0 {
			t.Error("no system/init between the turn's result and the next: the message got no turn of its own")
		}
		if strings.Contains(shape.texts[first], capturedMarker) {
			t.Errorf("the turn's own reply carries %s: the message joined the running turn", capturedMarker)
		}
		if !strings.Contains(shape.texts[second], capturedMarker) {
			t.Errorf("the message's turn replies %q, without %s: the model did not act on it", shape.texts[second], capturedMarker)
		}
	})
}

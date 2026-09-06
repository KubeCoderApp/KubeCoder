package claudeshim

import "testing"

// Three captures record an ordering rather than a shape: which of a turn's `result` events the
// background work's `task_notification` falls on either side of. A re-capture in which the model
// answered inline, waited for the task when it was told not to, or dispatched fewer sub-agents than
// it was asked for would land a golden that no longer shows what it was taken to show, and the tests
// reading it would go quietly vacuous. goldens/capture.sh refuses such a run at capture time; this
// holds the same of the committed bytes.

// taskEvent is one task-bookkeeping event: where it falls in the stream, the task it names, and the
// two flags that decide whose conversation the task's completion is delivered into.
type taskEvent struct {
	at            int
	id            string
	kind          string
	backgrounded  bool
	subagentOwned bool
}

// recordBool reads a bool field off a decoded record, or false when it is absent or another type.
func recordBool(record map[string]any, key string) bool {
	value, _ := record[key].(bool)
	return value
}

// captureShape is a capture's task bookkeeping and the positions of its `result` and `init` events.
type captureShape struct {
	started  []taskEvent
	notified []taskEvent
	progress []taskEvent
	inits    []taskEvent
	results  []int
}

func readCaptureShape(t *testing.T, name string) captureShape {
	t.Helper()
	records, err := goldenRecords(name)
	if err != nil {
		t.Fatalf("reading golden %s: %v", name, err)
	}
	var shape captureShape
	for at, record := range records {
		event := taskEvent{
			at:            at,
			id:            recordString(record, "task_id"),
			kind:          recordString(record, "task_type"),
			backgrounded:  recordBool(record, "is_backgrounded"),
			subagentOwned: recordBool(record, "owned_by_subagent"),
		}
		switch recordString(record, "type") {
		case "result":
			shape.results = append(shape.results, at)
		case "system":
			switch recordString(record, "subtype") {
			case "task_started":
				shape.started = append(shape.started, event)
			case "task_notification":
				shape.notified = append(shape.notified, event)
			case "task_progress":
				shape.progress = append(shape.progress, event)
			case "init":
				shape.inits = append(shape.inits, event)
			}
		}
	}
	if len(shape.results) < 2 {
		t.Fatalf("%s carries %d result events: the CLI ran no delivery turn after the model's own", name, len(shape.results))
	}
	return shape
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

// TestCapturedTaskStreamsHoldTheirOrdering asserts each task capture still brackets its first
// `result` the way the scenario that took it exists to record.
func TestCapturedTaskStreamsHoldTheirOrdering(t *testing.T) {
	t.Run("the completion outlives the turn", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessTask)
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
		first := shape.results[0]
		if len(before(shape.started, first)) == 0 {
			t.Error("no task_started before the turn's first result: the model answered inline")
		}
		if len(before(shape.notified, first)) == 0 {
			t.Error("no task_notification before the turn's first result: the model waited instead of working on")
		}
	})

	t.Run("four sub-agents dispatched at once", func(t *testing.T) {
		shape := readCaptureShape(t, GoldenHeadlessSubagents)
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
}

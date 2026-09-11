package headless

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/claudeshim"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// A turn ends where the stream says the work is done. These drive runTurn over the committed
// captures of the real binary wherever one holds the shape under test, so what the engine is held to
// is what a `claude` process actually emitted: the model's own result, then one delivery turn per
// background completion the CLI still owes it. Ending on the wrong one closes stdin and reaps the
// process with that completion queued behind it — the defect card #840 reported.

// captureLines is one committed capture's stream-json lines.
func captureLines(t *testing.T, name string) []string {
	t.Helper()
	body, err := claudeshim.Golden(name)
	if err != nil {
		t.Fatalf("reading golden %s: %v", name, err)
	}
	return splitStream(string(body))
}

// driveCapture runs one turn whose stdout is the given lines and returns the resolved result event.
func driveCapture(t *testing.T, e *Engine, sp *fakeSpawner, name string, lines []string) (*fakeProcess, *contracts.ResultEvent) {
	t.Helper()
	if err := e.Send(name, "go"); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	for _, line := range lines {
		p.emit(line)
	}
	ch, err := e.StreamResponse(context.Background(), name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	_, result, _ := collect(t, ch)
	if result == nil {
		t.Fatal("the turn resolved without a result event")
	}
	return p, result
}

// TS-215-09 (V01): a completion queued while the model was mid-turn is delivered in a follow-up turn
// of its own. The turn's reply carries THAT turn's answer, so the completion reached the model
// instead of dying with the reaped process — behind the model's own answer, which the reply keeps.
func TestTurnOutlivesAMidTurnCompletion(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	_, result := driveCapture(t, e, sp, snap.Name, captureLines(t, claudeshim.GoldenHeadlessTaskMidTurn))
	if result.Result == nil {
		t.Fatal("the turn resolved with no result text")
	}
	want := "all five ran\n\nThe background `sleep 3` command has completed successfully."
	if got := *result.Result; got != want {
		t.Errorf("result = %q, want the model's own answer then the delivery turn's: %q", got, want)
	}
	if result.IsError != nil {
		t.Errorf("isError = %v, want unset", result.IsError)
	}
}

// TS-215-10 (V02, V03): the card's own incident — four `Agent` sub-agents dispatched in one turn and
// left running. The turn is not resolved on the coordinator's own result, and the four deliveries
// that follow it all reach the model.
func TestTurnOutlivesFourDispatchedSubagents(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	_, result := driveCapture(t, e, sp, snap.Name, captureLines(t, claudeshim.GoldenHeadlessSubagents))
	if result.Result == nil {
		t.Fatal("the turn resolved with no result text")
	}
	want := strings.Join([]string{
		"four dispatched",
		`Agent "Run alpha command" completed: executed successfully with output "alpha".`,
		`Agent "Run bravo command" completed: executed successfully with output "bravo".`,
		`Agent "Run charlie command" completed: executed successfully with output "charlie".`,
		"Agent \"Run delta command\" completed: executed successfully with output \"delta\".\n\nAll four sub-agents have now completed:\n- **alpha**: ✓ completed\n- **bravo**: ✓ completed\n- **charlie**: ✓ completed\n- **delta**: ✓ completed\n\nEach agent successfully slept for 6 seconds and printed its assigned word.",
	}, "\n\n")
	if got := *result.Result; got != want {
		t.Errorf("result = %q, want every delivery in order, ending on the fourth sub-agent's", got)
	}
}

// TS-215-13 (V02): the coordinator dispatches four sub-agents and ends its turn with all four still
// running — the incident card #840 reported. The CLI wakes it once per completion, so the send may
// not resolve until the fourth delivery: resolving on the first closes stdin with three completions
// still queued behind it. No capture holds this shape (in the committed four-sub-agent stream all
// four completions land before the model's own result), so the stream is authored from the events
// that one carries.
func TestTurnOutlivesFourSubagentsLeftRunning(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	ids := []string{"t1", "t2", "t3", "t4"}
	lines := []string{`{"type":"system","subtype":"init","session_id":"s"}`}
	for _, id := range ids {
		lines = append(lines, `{"type":"system","subtype":"task_started","task_id":"`+id+`","task_type":"local_agent","is_backgrounded":true}`)
	}
	// The coordinator ends its turn with all four running, and — dispatched together on comparable
	// work — they finish together, so four completions queue before the CLI delivers any of them.
	lines = append(lines, `{"type":"result","result":"four dispatched","session_id":"s"}`)
	for _, id := range ids {
		lines = append(lines, `{"type":"system","subtype":"task_notification","task_id":"`+id+`"}`)
	}
	for i := range ids {
		lines = append(lines,
			`{"type":"system","subtype":"init","session_id":"s"}`,
			`{"type":"result","result":"agent `+string(rune('1'+i))+` delivered","session_id":"s"}`)
	}

	p, result := driveCapture(t, e, sp, snap.Name, lines)
	if result.Result == nil {
		t.Fatal("the turn resolved with no result text")
	}
	want := "four dispatched\n\nagent 1 delivered\n\nagent 2 delivered\n\nagent 3 delivered\n\nagent 4 delivered"
	if got := *result.Result; got != want {
		t.Errorf("result = %q, want through the fourth delivery: the turn was resolved with completions still queued", got)
	}
	p.waitKilled(t)
}

// TS-215-11 (V05): the fail-safe, and its whole scope. The stream goes silent right after the model's
// own result with a completion the CLI never delivered — the one ambiguous end — so the turn resolves
// on the quiet window with the answer it does have rather than parking the session forever (nothing
// else bounds a turn: stdin is held open by design, so no EOF rescues a held one).
func TestQuietWindowResolvesADeliveryThatNeverCame(t *testing.T) {
	e, sp := newTestEngine(t)
	fire := make(chan time.Time, 1)
	fire <- time.Time{}
	e.after = func(time.Duration) <-chan time.Time { return fire }
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}

	// The capture, cut off after the model's own result: the delivery turn never runs.
	lines := captureLines(t, claudeshim.GoldenHeadlessTaskMidTurn)
	cut := 0
	for i, line := range lines {
		if event, ok := parseObj(line); ok && getStr(event, "type") == "result" {
			cut = i + 1
			break
		}
	}
	if cut == 0 {
		t.Fatal("the capture carries no result event to cut at")
	}

	p, result := driveCapture(t, e, sp, snap.Name, lines[:cut])
	if result.Result == nil || *result.Result != "all five ran" {
		t.Errorf("result = %v, want the model's own answer", result.Result)
	}
	p.waitKilled(t)
}

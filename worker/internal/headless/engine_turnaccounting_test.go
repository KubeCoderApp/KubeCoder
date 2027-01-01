package headless

import (
	"context"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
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
	if err := e.Send(name, "go", false); err != nil {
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

	lines := captureLines(t, claudeshim.GoldenHeadlessSubagents)
	_, result := driveCapture(t, e, sp, snap.Name, lines)
	if result.Result == nil {
		t.Fatal("the turn resolved with no result text")
	}
	// The model's own result, then one delivery per sub-agent. The reply joins every text the five
	// carry, in order — a delivery answered empty adds none — so it ends on the fourth delivery's.
	var results []string
	for _, line := range lines {
		if obj, ok := parseObj(line); ok && getStr(obj, "type") == "result" {
			results = append(results, getStr(obj, "result"))
		}
	}
	if len(results) != 5 || results[4] == "" {
		t.Fatalf("the capture's results are %q; the test means the model's own and four deliveries, the fourth with text", results)
	}
	var texts []string
	for _, text := range resultTexts(t, lines) {
		texts = append(texts, text.text)
	}
	want := strings.Join(texts, "\n\n")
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

// firstResultAt is the index of the first `result` event in lines.
func firstResultAt(t *testing.T, lines []string) int {
	t.Helper()
	for i, line := range lines {
		if event, ok := parseObj(line); ok && getStr(event, "type") == "result" {
			return i
		}
	}
	t.Fatal("the stream carries no result event")
	return -1
}

// lockedBuffer is a log sink the engine's goroutines write while the test reads it.
type lockedBuffer struct {
	mu  sync.Mutex
	buf strings.Builder
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// captureWarnings routes the process-global slog default into a buffer, warnings and up, for the
// rest of the test. No test in this package runs in parallel.
func captureWarnings(t *testing.T) *lockedBuffer {
	t.Helper()
	logs := &lockedBuffer{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelWarn})))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return logs
}

// driveToQuietWindow runs one turn whose stdout is the given lines and requires it to resolve on the
// quiet window, with the window's warning. Every line is buffered before the turn reads its first,
// and the window fires only once the engine has read them all: a turn resolved this way proves no
// event after the last result disarmed the window.
func driveToQuietWindow(t *testing.T, e *Engine, sp *fakeSpawner, name string, lines []string) (*fakeProcess, *contracts.ResultEvent) {
	t.Helper()
	logs := captureWarnings(t)

	var p *fakeProcess
	sp.hold = make(chan struct{})
	e.after = func(time.Duration) <-chan time.Time {
		window := make(chan time.Time, 1)
		if len(p.lines) == 0 {
			window <- time.Time{}
		}
		return window
	}
	if err := e.Send(name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p = sp.next(t)
	for _, line := range lines {
		p.emit(line)
	}
	close(sp.hold)

	ch, err := e.StreamResponse(context.Background(), name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	_, result, _ := collect(t, ch)
	if result == nil {
		t.Fatal("the turn resolved without a result event")
	}
	if !strings.Contains(logs.String(), "headless turn resolved on the delivery quiet window") {
		t.Error("the turn resolved without the quiet window's warning")
	}
	return p, result
}

// wakeupAfterAbsorbedCompletions is card #961's incident sequence, built from the captures: the
// absorbed capture's backgrounded task, started and notified inside the running turn, twice under
// fresh ids, spliced into the wakeup capture ahead of the model's own result. The wakeup's turn then
// runs inside the quiet window the two charged deliveries arm.
func wakeupAfterAbsorbedCompletions(t *testing.T) []string {
	t.Helper()
	var taskEvents []string
	for _, line := range captureLines(t, claudeshim.GoldenHeadlessTaskAbsorbed) {
		event, _ := parseObj(line)
		sub := getStr(event, "subtype")
		if getStr(event, "task_id") == "t00000001" && (sub == "task_started" || sub == "task_notification") {
			taskEvents = append(taskEvents, line)
		}
	}
	if len(taskEvents) != 2 {
		t.Fatalf("the absorbed capture's background task has %d start/notification events, want 2", len(taskEvents))
	}

	wakeup := captureLines(t, claudeshim.GoldenHeadlessWakeup)
	if last, _ := parseObj(wakeup[len(wakeup)-1]); getStr(last, "type") != "command_lifecycle" || getStr(last, "state") != "completed" {
		t.Fatal("the wakeup capture no longer closes on a command_lifecycle trailing its result")
	}
	own := firstResultAt(t, wakeup)
	lines := slices.Clone(wakeup[:own])
	for _, id := range []string{"t0000000a", "t0000000b"} {
		for _, line := range taskEvents {
			lines = append(lines, strings.ReplaceAll(line, "t00000001", id))
		}
	}
	return append(lines, wakeup[own:]...)
}

// #962 (V09): a Bash call that hits its timeout is moved to the background mid-run, and its
// completion is delivered in a turn of its own. The capture holds the completion landing after the
// model's own result. The variant the card warns of — notified mid-turn and not consumed there — is
// the same events with the completion's own moved ahead of that result, and ending on the model's
// own result there closes stdin with the delivery still queued. The window never fires: each send
// must end on the delivery turn's result.
func TestTurnOutlivesAMovedTasksCompletion(t *testing.T) {
	captured := captureLines(t, claudeshim.GoldenHeadlessTaskMoved)
	own := firstResultAt(t, captured)
	notified := -1
	for i := own; i < len(captured); i++ {
		if event, _ := parseObj(captured[i]); getStr(event, "subtype") == "task_notification" {
			notified = i
			break
		}
	}
	if notified < 0 {
		t.Fatal("the moved capture carries no notification after the model's own result")
	}
	midTurn := slices.Concat(captured[:own], captured[own+1:notified+1], captured[own:own+1], captured[notified+1:])

	for _, c := range []struct {
		name  string
		lines []string
	}{
		{"completion after the result", captured},
		{"completion mid-turn", midTurn},
	} {
		t.Run(c.name, func(t *testing.T) {
			e, sp := newTestEngine(t)
			e.after = func(time.Duration) <-chan time.Time { return make(chan time.Time) }
			snap, err := e.Create(contracts.HeadlessCreateRequest{})
			if err != nil {
				t.Fatalf("Create: %v", err)
			}
			p, result := driveCapture(t, e, sp, snap.Name, c.lines)
			if result.Result == nil || *result.Result != "RETURNED\n\nNOTED" {
				t.Errorf("result = %v, want the model's own answer then the delivery turn's", result.Result)
			}
			p.waitKilled(t)
		})
	}
}

// #961 fault 1 (V06): a completion the model consumed inside its running turn gets no delivery turn,
// yet is charged one — charging reads nothing of what the model consumed (ruling D1) — so the send
// ends on the quiet window with the model's answer: a 30 s delay, never a hang.
func TestQuietWindowReleasesAnAbsorbedCompletion(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	p, result := driveToQuietWindow(t, e, sp, snap.Name, captureLines(t, claudeshim.GoldenHeadlessTaskAbsorbed))
	if result.Result == nil || *result.Result != "DONE" {
		t.Errorf("result = %v, want the model's own answer", result.Result)
	}
	p.waitKilled(t)
}

// #961 fault 2 (V07): the incident — two completions absorbed mid-turn, then an overdue wakeup
// firing inside the quiet window. The `command_lifecycle` trailing the wakeup's result leaves the
// window armed, so the send ends on it instead of reading busy until the caller gives up.
func TestQuietWindowSurvivesAWakeup(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	p, result := driveToQuietWindow(t, e, sp, snap.Name, wakeupAfterAbsorbedCompletions(t))
	if result.Result == nil || *result.Result != "SCHEDULED\n\nAWAKE" {
		t.Errorf("result = %v, want the model's own answer then the wakeup's", result.Result)
	}
	p.waitKilled(t)
}

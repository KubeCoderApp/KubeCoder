package claudeshim

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"
	"time"
)

// sessionIDOf is the id the stream reports, which is what the engine captures for `--resume`.
func sessionIDOf(t *testing.T, events []map[string]any) string {
	t.Helper()
	inits := eventsOf(events, "system", "init")
	if len(inits) == 0 {
		t.Fatalf("the stream carries no init event")
	}
	id := recordString(inits[0], "session_id")
	if id == "" {
		t.Fatalf("the init event carries no session_id")
	}
	return id
}

// textDeltas counts a stream's partial-message `text_delta` events and joins their text, which is
// what a reader rendering the partial messages shows.
func textDeltas(events []map[string]any) (int, string) {
	var count int
	var text strings.Builder
	for _, event := range eventsOf(events, "stream_event", "") {
		partial, _ := event["event"].(map[string]any)
		delta, _ := partial["delta"].(map[string]any)
		if recordString(partial, "type") == "content_block_delta" && recordString(delta, "type") == "text_delta" {
			count++
			text.WriteString(recordString(delta, "text"))
		}
	}
	return count, text.String()
}

// TestHeadlessSuccessTurn drives one plain prompt: the captured successful turn replayed with this
// session's identifiers, the prompt as the model's answer, and the transcript beside it.
func TestHeadlessSuccessTurn(t *testing.T) {
	prompt := "count the beans"
	run := newRun(t, headlessArgv(), envelope(prompt))

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}

	events := run.events(t)
	sessionID := sessionIDOf(t, events)
	if strings.HasPrefix(sessionID, captureUUIDStem) {
		t.Errorf("session id %q is the capture's, not a fresh one", sessionID)
	}
	if got := recordString(eventsOf(events, "system", "init")[0], "cwd"); got != run.cwd {
		t.Errorf("init cwd = %q, want %q", got, run.cwd)
	}
	for _, event := range events {
		if id := recordString(event, "session_id"); id != "" && id != sessionID {
			t.Errorf("event %q carries session id %q, want %q", recordString(event, "type"), id, sessionID)
		}
	}

	assistants := eventsOf(events, "assistant", "")
	if len(assistants) == 0 {
		t.Fatal("the stream carries no assistant event")
	}
	if got := assistantText(assistants[len(assistants)-1]); got != prompt {
		t.Errorf("assistant text = %q, want the prompt echoed back", got)
	}
	deltas, streamed := textDeltas(events)
	if deltas == 0 {
		t.Error("the stream carries no text_delta: the captured partial messages are not replayed")
	}
	if streamed != prompt {
		t.Errorf("the text deltas add up to %q, want the prompt echoed back", streamed)
	}

	results := eventsOf(events, "result", "")
	if len(results) != 1 {
		t.Fatalf("the stream carries %d result events, want 1", len(results))
	}
	if got := recordString(results[0], "result"); got != prompt {
		t.Errorf("result text = %q, want the prompt echoed back", got)
	}
	if isError, _ := results[0]["is_error"].(bool); isError {
		t.Error("the successful turn's result is flagged as an error")
	}
	if got := events[len(events)-1]; recordString(got, "type") != "result" {
		t.Errorf("the stream ends on a %q event, want result", recordString(got, "type"))
	}

	transcript := run.transcript(t, sessionID)
	var lastPrompt, text, stamp string
	for _, record := range transcript {
		switch recordString(record, "type") {
		case "last-prompt":
			lastPrompt = recordString(record, "lastPrompt")
		case "assistant":
			text = assistantText(record)
		case "user":
			stamp = recordString(record, "timestamp")
			message, _ := record["message"].(map[string]any)
			if got := recordString(message, "content"); got != prompt {
				t.Errorf("the transcript's user record carries %q, want the prompt", got)
			}
		}
	}
	if lastPrompt != prompt {
		t.Errorf("transcript last-prompt = %q, want the prompt", lastPrompt)
	}
	if text != prompt {
		t.Errorf("transcript assistant text = %q, want the answer", text)
	}
	written, err := time.Parse(time.RFC3339, stamp)
	if err != nil {
		t.Fatalf("the transcript's user record has an unparseable timestamp %q: %v", stamp, err)
	}
	if time.Since(written) > time.Minute {
		t.Errorf("the transcript's timestamp %q is not this turn's", stamp)
	}
}

// TestAnswerWriterSplitDeltas: an answer the capture streamed in several deltas is echoed whole in
// each text block's first delta and blanked in the rest, so the deltas still add up to the echoed
// answer, block by block and message by message; a delta of another kind keeps its captured value.
func TestAnswerWriterSplitDeltas(t *testing.T) {
	partial := func(event string) map[string]any {
		var decoded map[string]any
		if err := json.Unmarshal([]byte(event), &decoded); err != nil {
			t.Fatalf("decoding %s: %v", event, err)
		}
		return map[string]any{"type": "stream_event", "event": decoded}
	}
	stream := []map[string]any{
		partial(`{"type":"message_start"}`),
		partial(`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello "}}`),
		partial(`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"from the capture"}}`),
		partial(`{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{}"}}`),
		partial(`{"type":"content_block_delta","index":2,"delta":{"type":"text_delta","text":"again"}}`),
		partial(`{"type":"message_start"}`),
		partial(`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"next message"}}`),
	}
	echo := &answerWriter{answer: "count the beans", answered: map[string]bool{}}
	var got []string
	for _, event := range stream {
		echo.rewrite(event)
		delta, _ := event["event"].(map[string]any)["delta"].(map[string]any)
		got = append(got, recordString(delta, "text")+recordString(delta, "partial_json"))
	}
	want := []string{"", "count the beans", "", "{}", "count the beans", "", "count the beans"}
	if !slices.Equal(got, want) {
		t.Errorf("deltas = %q, want %q", got, want)
	}
}

// TestHeadlessFailScript: `!fail` replays the captured error turn, which lands the engine's session
// in its error status, and ends the process the way the captured run did.
func TestHeadlessFailScript(t *testing.T) {
	run := newRun(t, headlessArgv(), envelope("!fail please"))

	if status := RunHeadless(run.opts); status != 1 {
		t.Fatalf("status = %d, want 1: %s", status, run.stderr.String())
	}

	events := run.events(t)
	results := eventsOf(events, "result", "")
	if len(results) != 1 {
		t.Fatalf("the stream carries %d result events, want 1", len(results))
	}
	if isError, _ := results[0]["is_error"].(bool); !isError {
		t.Error("the error turn's result is not flagged as an error")
	}
	if got := recordString(results[0], "subtype"); got != "success" {
		t.Errorf("result subtype = %q, want the captured %q", got, "success")
	}
	if got := recordString(results[0], "result"); got == "" {
		t.Error("the error result carries no text")
	}
}

// TestHeadlessTaskScript: `!task` replays the captured background-task turn — the pair the engine's
// pending-task rule keys off, and a second result that resolves the turn.
func TestHeadlessTaskScript(t *testing.T) {
	run := newRun(t, headlessArgv(), envelope("!task"))

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}

	events := run.events(t)
	started := eventsOf(events, "system", "task_started")
	notified := eventsOf(events, "system", "task_notification")
	results := eventsOf(events, "result", "")
	if len(started) != 1 || len(notified) != 1 {
		t.Fatalf("got %d task_started and %d task_notification events, want one of each", len(started), len(notified))
	}
	if recordString(started[0], "task_id") != recordString(notified[0], "task_id") {
		t.Error("the task_notification does not clear the task_started's id")
	}
	if len(results) != 2 {
		t.Fatalf("got %d result events, want the yield and the terminal one", len(results))
	}

	// The ordering the pending-task rule needs: the first result falls inside the task's bracket
	// (so it is a yield, not the answer) and the terminal one falls after it.
	order := map[string]int{}
	for i, event := range events {
		switch {
		case recordString(event, "subtype") == "task_started":
			order["started"] = i
		case recordString(event, "subtype") == "task_notification":
			order["notified"] = i
		case recordString(event, "type") == "result":
			if _, ok := order["yield"]; !ok {
				order["yield"] = i
			} else {
				order["terminal"] = i
			}
		}
	}
	if !(order["started"] < order["yield"] && order["yield"] < order["notified"] && order["notified"] < order["terminal"]) {
		t.Errorf("events are out of order: %v", order)
	}
}

// TestHeadlessAnswersEveryEnvelopeUntilEOF: the engine leaves stdin open across a turn and closes it
// to end the process, so a second envelope is a second turn and EOF is what ends the run.
func TestHeadlessAnswersEveryEnvelopeUntilEOF(t *testing.T) {
	run := newRun(t, headlessArgv(), envelope("first")+envelope("second"))

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}

	events := run.events(t)
	if got := len(eventsOf(events, "result", "")); got != 2 {
		t.Fatalf("got %d result events, want one per envelope", got)
	}
	if got := len(eventsOf(events, "system", "init")); got != 2 {
		t.Errorf("got %d init events, want one per turn", got)
	}

	transcript := run.transcript(t, sessionIDOf(t, events))
	// The capture writes a `last-prompt` on either side of the answer, so a turn records its prompt
	// more than once; the turn boundary is what decides the order the recorded prompt changes in.
	transcriptPrompts := func() []string {
		var prompts []string
		for _, record := range transcript {
			if recordString(record, "type") != "last-prompt" {
				continue
			}
			prompt := recordString(record, "lastPrompt")
			if len(prompts) == 0 || prompts[len(prompts)-1] != prompt {
				prompts = append(prompts, prompt)
			}
		}
		return prompts
	}
	prompts := transcriptPrompts()
	if len(prompts) != 2 || prompts[0] != "first" || prompts[1] != "second" {
		t.Errorf("the transcript records %v, want both turns' prompts in order", prompts)
	}
}

// TestHeadlessResumeKeepsTheSessionID: `--resume` continues the session the worker names, so the
// transcript it appends to is the one that session already has.
func TestHeadlessResumeKeepsTheSessionID(t *testing.T) {
	const sessionID = "11111111-2222-4333-8444-555555555555"
	run := newRun(t, headlessArgv("--resume", sessionID), envelope("carry on"))

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}
	if got := sessionIDOf(t, run.events(t)); got != sessionID {
		t.Errorf("session id = %q, want the resumed %q", got, sessionID)
	}
	if len(run.transcript(t, sessionID)) == 0 {
		t.Error("the resumed session's transcript is empty")
	}
}

// TestHeadlessRejectsStdinThatIsNotAnEnvelope: the worker writes exactly one shape to a turn's
// stdin, so anything else is an error rather than a silently empty turn.
func TestHeadlessRejectsStdinThatIsNotAnEnvelope(t *testing.T) {
	run := newRun(t, headlessArgv(), "not json\n")

	if status := RunHeadless(run.opts); status != 1 {
		t.Fatalf("status = %d, want 1", status)
	}
	if !strings.Contains(run.stderr.String(), "stream-json user envelope") {
		t.Errorf("stderr does not say what was wrong: %q", run.stderr.String())
	}
}

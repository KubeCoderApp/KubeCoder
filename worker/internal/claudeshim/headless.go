package claudeshim

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"strings"
	"time"
)

// script is one prompt-prefix scripted response: the capture it replays, whether the model's answer
// is the prompt echoed back, and the status the process exits with when the turn ends.
type script struct {
	stream string
	echo   bool
	exit   int
}

// scripts is the whole scripting table — `!fail` and `!task`, nothing more.
//
// `!fail` replays the captured error turn, whose terminal `result` carries `is_error` and lands the
// engine's session in its error status, and ends the process at 1 the way the captured run did.
// `!task` replays the captured background-task turn: its `task_started` / `task_notification` pair
// drives the engine's pending-task rule and its second, unbracketed `result` resolves the turn — an
// unmatched pending task would leave the engine waiting for EOF instead.
var scripts = map[string]script{
	"!fail": {stream: GoldenHeadlessError, exit: 1},
	"!task": {stream: GoldenHeadlessTask},
}

// plainScript answers every other prompt from the captured successful turn, with the prompt itself
// as the model's answer, so a caller can tell its own turn's answer from another's.
var plainScript = script{stream: GoldenHeadlessSuccess, echo: true}

// scriptFor selects the response for a prompt off its first word.
func scriptFor(prompt string) script {
	if fields := strings.Fields(prompt); len(fields) > 0 {
		if scripted, ok := scripts[fields[0]]; ok {
			return scripted
		}
	}
	return plainScript
}

// headless runs the `--print` mode: the SessionStart hooks once, then one turn per stream-json user
// envelope on stdin until EOF. The engine leaves stdin open across a turn and closes it to end the
// process, so EOF — not the terminal result — is what ends the run.
func (s *shim) headless() int {
	if err := s.emitSessionStartHooks(); err != nil {
		return s.fail(err)
	}

	reader := bufio.NewReader(s.opts.Stdin)
	for {
		line, readErr := reader.ReadString('\n')
		if strings.TrimSpace(line) != "" {
			prompt, err := userPrompt(line)
			if err != nil {
				return s.fail(err)
			}
			s.log.write(logLine{Event: "stdin", Text: prompt})
			status, err := s.turn(prompt)
			if err != nil {
				return s.fail(err)
			}
			if status != 0 {
				return status
			}
		}
		if readErr != nil {
			if readErr == io.EOF {
				return 0
			}
			return s.fail(readErr)
		}
	}
}

// fail reports a run-ending error on stderr and returns the status the process exits with.
func (s *shim) fail(err error) int {
	fmt.Fprintf(s.opts.Stderr, "claude: %v\n", err)
	return 1
}

// emitSessionStartHooks runs the SessionStart hooks and reports each through the `hook_started` /
// `hook_response` pair the real binary emits around it, before the turn's `init`.
func (s *shim) emitSessionStartHooks() error {
	source := s.hookSource()
	hookID := ""
	return s.runSessionStartHooks(func(run *hookRun) error {
		if run == nil {
			hookID = newUUID()
		}
		event, err := s.hookStreamEvent(hookID, source, run)
		if err != nil {
			return err
		}
		return s.emit(event)
	})
}

// turn answers one user message: the scripted capture replayed with this session's identifiers and
// this turn's answer, bracketed by the transcript records the worker's readers fold over. Every
// turn opens its own `init`, as the captured task turn's continuation does.
func (s *shim) turn(prompt string) (int, error) {
	script := scriptFor(prompt)
	events, err := goldenRecords(script.stream)
	if err != nil {
		return 0, err
	}
	replace := newReplacer(events, s.sessionID, s.opts.Cwd, s.home)

	answer := terminalResultText(events)
	var echo *answerWriter
	if script.echo {
		answer = prompt
		echo = &answerWriter{answer: answer, answered: map[string]bool{}}
	}

	before, after, err := s.transcriptTurn(prompt, answer, time.Now())
	if err != nil {
		return 0, err
	}
	if err := s.appendTranscript(before); err != nil {
		return 0, err
	}

	for _, event := range events {
		// The captured stream opens with the pair of the hook that ran during the capture; this run
		// reported the hooks it ran itself, at session start.
		if isHookEvent(event) {
			continue
		}
		event = replace.rewrite(event).(map[string]any)
		if echo != nil {
			echo.rewrite(event)
		}
		if err := s.emit(event); err != nil {
			return 0, err
		}
	}
	return script.exit, s.appendTranscript(after)
}

// userPrompt reads the prompt out of one stream-json user envelope — the single line the engine
// writes to a turn's stdin (userEnvelope, worker/internal/headless/process.go).
func userPrompt(line string) (string, error) {
	var envelope struct {
		Type    string `json:"type"`
		Message struct {
			Content string `json:"content"`
		} `json:"message"`
	}
	if err := json.Unmarshal([]byte(line), &envelope); err != nil {
		return "", fmt.Errorf("stdin is not a stream-json user envelope: %w", err)
	}
	if envelope.Type != "user" {
		return "", fmt.Errorf("stdin carries a %q envelope, not a user message", envelope.Type)
	}
	return envelope.Message.Content, nil
}

// isHookEvent reports whether an event is one of the pair a hook run is reported through.
func isHookEvent(event map[string]any) bool {
	if recordString(event, "type") != "system" {
		return false
	}
	subtype := recordString(event, "subtype")
	return subtype == "hook_started" || subtype == "hook_response"
}

// terminalResultText is the answer the captured stream ends on: the last `result` event's text.
func terminalResultText(events []map[string]any) string {
	answer := ""
	for _, event := range events {
		if recordString(event, "type") == "result" {
			answer = recordString(event, "result")
		}
	}
	return answer
}

// answerWriter rewrites one replayed turn's model answer into every event that carries it: an
// assistant message's text blocks, a result event's text, and a text block's partial-message
// deltas — the whole answer in the block's first `text_delta` and nothing in the rest, so the
// deltas a reader concatenates add up to the same answer the assistant event carries.
type answerWriter struct {
	answer string

	// answered is the current message's text blocks, by `index`, a delta has carried the answer into.
	answered map[string]bool
}

func (w *answerWriter) rewrite(event map[string]any) {
	switch recordString(event, "type") {
	case "assistant":
		setAssistantText(event, w.answer)
	case "result":
		event["result"] = w.answer
	case "stream_event":
		partial, _ := event["event"].(map[string]any)
		switch recordString(partial, "type") {
		case "message_start":
			w.answered = map[string]bool{}
		case "content_block_delta":
			delta, _ := partial["delta"].(map[string]any)
			if recordString(delta, "type") != "text_delta" {
				return
			}
			index := fmt.Sprint(partial["index"])
			if w.answered[index] {
				delta["text"] = ""
				return
			}
			delta["text"] = w.answer
			w.answered[index] = true
		}
	}
}

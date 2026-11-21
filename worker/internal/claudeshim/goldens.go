package claudeshim

import (
	"bytes"
	"crypto/rand"
	"embed"
	"encoding/json"
	"fmt"
	"strings"
)

// goldenFS holds the captures of the real binary, taken by goldens/capture.sh, which records the
// binary each one came from in goldens/provenance.json — per capture, so the record says which
// binary each golden answers for. The shim emits their bodies rather than authored ones, so the
// worker's readers see the real binary's shapes. The turn-accounting streams other than
// headless_task, which the shim scripts as `!task`, are the exception it does not script, and so are
// the captures of a message written into a running turn and the transcript beside one: they are
// evidence about where a turn's terminal result falls and how the binary takes such a message in,
// read through Golden below. The PreToolUse
// payloads are not emitted either — the shim runs no tool — and are what the write-scope hook's
// tests decide over (internal/sandbox).
// capture.sh and provenance.json are the record, not inputs, and are not embedded.
//
//go:embed goldens/headless_success.jsonl goldens/headless_error.jsonl goldens/headless_task.jsonl
//go:embed goldens/headless_task_midturn.jsonl goldens/headless_subagents.jsonl
//go:embed goldens/headless_task_moved.jsonl goldens/headless_task_absorbed.jsonl
//go:embed goldens/headless_wakeup.jsonl
//go:embed goldens/headless_nudge_taskstop.jsonl goldens/headless_nudge_waiting.jsonl
//go:embed goldens/headless_subagents_resumed.jsonl
//go:embed goldens/headless_message_absorbed.jsonl goldens/headless_message_late.jsonl
//go:embed goldens/transcript_headless.jsonl goldens/transcript_interactive.jsonl
//go:embed goldens/transcript_message_absorbed.jsonl
//go:embed goldens/status_interactive.json
//go:embed goldens/hook_session_start_startup.json goldens/hook_session_start_resume.json
//go:embed goldens/hook_user_prompt_submit.json goldens/hook_stop.json
//go:embed goldens/hook_pre_tool_use_write.json goldens/hook_pre_tool_use_edit.json
//go:embed goldens/hook_pre_tool_use_notebook_edit.json
var goldenFS embed.FS

// The captures, by file name. They are exported with Golden below because the reader packages'
// agreement tests parse the raw capture and the shim's own output with the same parser and compare
// what each derives — the import direction stays one-way, from them to here.
const (
	GoldenHeadlessSuccess           = "headless_success.jsonl"
	GoldenHeadlessError             = "headless_error.jsonl"
	GoldenHeadlessTask              = "headless_task.jsonl"
	GoldenHeadlessTaskMidTurn       = "headless_task_midturn.jsonl"
	GoldenHeadlessSubagents         = "headless_subagents.jsonl"
	GoldenHeadlessTaskMoved         = "headless_task_moved.jsonl"
	GoldenHeadlessTaskAbsorbed      = "headless_task_absorbed.jsonl"
	GoldenHeadlessWakeup            = "headless_wakeup.jsonl"
	GoldenHeadlessNudgeTaskStop     = "headless_nudge_taskstop.jsonl"
	GoldenHeadlessNudgeWaiting      = "headless_nudge_waiting.jsonl"
	GoldenHeadlessSubagentsResumed  = "headless_subagents_resumed.jsonl"
	GoldenHeadlessMessageAbsorbed   = "headless_message_absorbed.jsonl"
	GoldenHeadlessMessageLate       = "headless_message_late.jsonl"
	GoldenTranscriptHeadless        = "transcript_headless.jsonl"
	GoldenTranscriptInteractive     = "transcript_interactive.jsonl"
	GoldenTranscriptMessageAbsorbed = "transcript_message_absorbed.jsonl"
	GoldenStatusInteractive         = "status_interactive.json"
	GoldenHookSessionStartStartup   = "hook_session_start_startup.json"
	GoldenHookSessionStartResume    = "hook_session_start_resume.json"
	GoldenHookUserPromptSubmit      = "hook_user_prompt_submit.json"
	GoldenHookStop                  = "hook_stop.json"
	GoldenHookPreToolUseWrite       = "hook_pre_tool_use_write.json"
	GoldenHookPreToolUseEdit        = "hook_pre_tool_use_edit.json"
	GoldenHookPreToolUseNotebook    = "hook_pre_tool_use_notebook_edit.json"
)

// Golden returns one capture's bytes, by file name.
func Golden(name string) ([]byte, error) {
	return goldenFS.ReadFile("goldens/" + name)
}

// captureCwd and captureHome are the fixed paths capture.sh ran everything under (its CAPTURE_ROOT):
// every replay substitutes this run's own cwd and home for them.
const (
	captureCwd  = "/tmp/claude-shim-capture/work"
	captureHome = "/tmp/claude-shim-capture/home"
)

// captureUUIDStem is the scrub's synthetic uuid stem (goldens/provenance.json, syntheticValues):
// every identifier under it is remapped, so two turns of one session never repeat a uuid.
const captureUUIDStem = "00000000-0000-4000-8000-"

// goldenRecords decodes an embedded golden into one map per line, in file order. Numbers are kept
// as literals (json.Number) so a replayed event carries the captured digits rather than a float
// rendering of them.
func goldenRecords(name string) ([]map[string]any, error) {
	body, err := goldenFS.ReadFile("goldens/" + name)
	if err != nil {
		return nil, err
	}
	var records []map[string]any
	for _, line := range strings.Split(string(body), "\n") {
		if strings.TrimSpace(line) == "" {
			continue
		}
		decoder := json.NewDecoder(strings.NewReader(line))
		decoder.UseNumber()
		var record map[string]any
		if err := decoder.Decode(&record); err != nil {
			return nil, fmt.Errorf("golden %s: %w", name, err)
		}
		records = append(records, record)
	}
	return records, nil
}

// replacer rewrites captured records into this run's world: the capture's session id becomes this
// session's, its uuids fresh ones — consistently within one replacer, so a record's parent links
// still resolve — and its capture-root paths this run's cwd and home.
type replacer struct {
	captureSessionID string
	sessionID        string
	cwd              string
	home             string
	uuids            map[string]string
}

// newReplacer builds the rewriter for one turn's records. The capture's own session id is read off
// the records rather than pinned to a constant, so a re-capture needs no code change.
func newReplacer(records []map[string]any, sessionID, cwd, home string) *replacer {
	r := &replacer{sessionID: sessionID, cwd: cwd, home: home, uuids: map[string]string{}}
	for _, record := range records {
		for _, key := range []string{"session_id", "sessionId"} {
			if id, ok := record[key].(string); ok && id != "" {
				r.captureSessionID = id
				return r
			}
		}
	}
	return r
}

// rewrite walks one decoded record in place and returns it.
func (r *replacer) rewrite(value any) any {
	switch typed := value.(type) {
	case string:
		return r.text(typed)
	case map[string]any:
		for key, inner := range typed {
			typed[key] = r.rewrite(inner)
		}
		return typed
	case []any:
		for i := range typed {
			typed[i] = r.rewrite(typed[i])
		}
		return typed
	}
	return value
}

func (r *replacer) text(s string) string {
	if s == r.captureSessionID {
		return r.sessionID
	}
	if len(s) == 36 && strings.HasPrefix(s, captureUUIDStem) {
		mapped, ok := r.uuids[s]
		if !ok {
			mapped = newUUID()
			r.uuids[s] = mapped
		}
		return mapped
	}
	s = strings.ReplaceAll(s, captureCwd, r.cwd)
	return strings.ReplaceAll(s, captureHome, r.home)
}

// newUUID returns a fresh v4 uuid in the shape Claude Code's identifiers carry. crypto/rand.Read
// cannot fail: since Go 1.24 it panics on an unusable system source rather than returning an error.
func newUUID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
}

// marshalRecord renders one record as a JSONL line (no trailing newline).
func marshalRecord(record map[string]any) ([]byte, error) {
	var buf bytes.Buffer
	encoder := json.NewEncoder(&buf)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(record); err != nil {
		return nil, err
	}
	return bytes.TrimRight(buf.Bytes(), "\n"), nil
}

// recordString reads a string field off a decoded record, or "" when it is absent or another type.
func recordString(record map[string]any, key string) string {
	value, _ := record[key].(string)
	return value
}

// messageBlocks returns the content blocks of a record's `message`, or nothing when it has none.
func messageBlocks(record map[string]any) []any {
	message, _ := record["message"].(map[string]any)
	blocks, _ := message["content"].([]any)
	return blocks
}

// hasTextBlock reports whether a message carries a text block (a thinking- or tool-only one does not).
func hasTextBlock(record map[string]any) bool {
	for _, block := range messageBlocks(record) {
		if typed, ok := block.(map[string]any); ok && recordString(typed, "type") == "text" {
			return true
		}
	}
	return false
}

// setAssistantText rewrites every text block of an assistant message to text.
func setAssistantText(record map[string]any, text string) {
	for _, block := range messageBlocks(record) {
		if typed, ok := block.(map[string]any); ok && recordString(typed, "type") == "text" {
			typed["text"] = text
		}
	}
}

// setUserContent rewrites a user record's prompt. The worker's envelope carries one plain string,
// which is the shape the captured record holds too.
func setUserContent(record map[string]any, prompt string) {
	if message, ok := record["message"].(map[string]any); ok {
		message["content"] = prompt
	}
}

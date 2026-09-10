package claudeshim

import (
	"os"
	"path/filepath"
	"strings"
	"time"
)

// transcriptTimeLayout is the stamp Claude Code writes on every transcript record: RFC3339 with
// milliseconds, always Z. The worker's last-activity derivation parses it as RFC3339.
const transcriptTimeLayout = "2006-01-02T15:04:05.000Z07:00"

// claudeSettingsPath is the home's own settings file, the second hook scope.
func claudeSettingsPath(home string) string {
	return filepath.Join(home, ".claude", "settings.json")
}

// transcriptPath is where this session's transcript lives:
// ~/.claude/projects/<encoded cwd>/<session id>.jsonl, the cwd encoded by replacing every `/` and
// `.` with `-`. Both of the worker's transcript readers resolve the file the same way
// (worker/internal/session/transcript.go), so the two must not drift.
func (s *shim) transcriptPath() string {
	return filepath.Join(s.home, ".claude", "projects", encodeCwd(s.opts.Cwd), s.sessionID+".jsonl")
}

func encodeCwd(cwd string) string {
	return strings.NewReplacer("/", "-", ".", "-").Replace(cwd)
}

// appendTranscript appends records to this session's transcript, creating the project directory on
// the first write. Each record is one JSONL line, in the order given.
func (s *shim) appendTranscript(records []map[string]any) error {
	path := s.transcriptPath()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	var block []byte
	for _, record := range records {
		line, err := marshalRecord(record)
		if err != nil {
			return err
		}
		block = append(append(block, line...), '\n')
	}
	file, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	if _, err := file.Write(block); err != nil {
		file.Close()
		return err
	}
	return file.Close()
}

// transcriptTurn renders one turn's transcript records from the captured headless transcript,
// split at the model's answer: the records before it (the queue bookkeeping, the user record whose
// prompt the title derivation's prompt levels read, the latch) are written when the turn starts,
// the rest (the assistant record and the latch that follows it) when it ends. The capture writes a
// `last-prompt` record on either side of the answer, so a turn records the prompt the title
// resolves from twice. Every timestamp is this turn's, so the worker's last-activity derivation
// resolves.
//
// The capture's `attachment` records and its `thinking` assistant record are dropped: they carry
// the capture environment's tool and agent listings and that turn's own reasoning, neither of which
// is this run's to claim.
func (s *shim) transcriptTurn(prompt, answer string, now time.Time) (before, after []map[string]any, err error) {
	records, err := goldenRecords(GoldenTranscriptHeadless)
	if err != nil {
		return nil, nil, err
	}
	replace := newReplacer(records, s.sessionID, s.opts.Cwd, s.home)
	stamp := now.UTC().Format(transcriptTimeLayout)

	answered := false
	for _, record := range records {
		kind := recordString(record, "type")
		if kind == "attachment" || (kind == "assistant" && !hasTextBlock(record)) {
			continue
		}
		record = replace.rewrite(record).(map[string]any)
		if _, ok := record["timestamp"]; ok {
			record["timestamp"] = stamp
		}
		switch kind {
		case "queue-operation":
			if _, ok := record["content"]; ok {
				record["content"] = prompt
			}
		case "user":
			setUserContent(record, prompt)
		case "assistant":
			setAssistantText(record, answer)
		case "last-prompt":
			record["lastPrompt"] = prompt
		}
		if kind == "assistant" {
			answered = true
		}
		if answered {
			after = append(after, record)
		} else {
			before = append(before, record)
		}
	}
	return before, after, nil
}

// interactiveRecords renders one interactive turn from the captured interactive transcript, split
// at its first user record: before it the bookkeeping the process writes when it starts (the mode,
// permission-mode, latch, bridge-session and file-history records, which carry no prompt), from it
// on the rest of the capture — the turn itself: the user record, a `last-prompt` on either side of
// the answer, the `ai-title` record the worker's title derivation resolves from, the assistant
// record and the two `system` records after it. The capture
// re-asserts the mode/permission-mode/latch/bridge-session state inside the turn as well, so only
// the file-history snapshot is written once for the session. A session start writes both halves,
// every later turn only the second.
//
// prompt is the user record's content; "" leaves the capture's own. The model's answer is the
// capture's throughout: the shim has none of its own to write, and no worker reader reads it — the
// title comes from the `ai-title` record, which is replayed as captured.
//
// The capture's `attachment` records are dropped: they carry the capture environment's tool and
// agent listings, which are not this run's to claim. Every timestamp is this turn's, so the
// worker's last-activity derivation resolves to when the turn happened.
func (s *shim) interactiveRecords(prompt string, now time.Time) (start, turn []map[string]any, err error) {
	records, err := goldenRecords(GoldenTranscriptInteractive)
	if err != nil {
		return nil, nil, err
	}
	replace := newReplacer(records, s.sessionID, s.opts.Cwd, s.home)
	stamp := now.UTC().Format(transcriptTimeLayout)

	turned := false
	for _, record := range records {
		kind := recordString(record, "type")
		if kind == "attachment" {
			continue
		}
		if kind == "user" {
			turned = true
		}
		record = replace.rewrite(record).(map[string]any)
		if _, ok := record["timestamp"]; ok {
			record["timestamp"] = stamp
		}
		if kind == "user" && prompt != "" {
			setUserContent(record, prompt)
		}
		if turned {
			turn = append(turn, record)
		} else {
			start = append(start, record)
		}
	}
	return start, turn, nil
}

// assistantTextOf is the answer a rendered turn carries — what the Stop hook reports as the last
// assistant message.
func assistantTextOf(records []map[string]any) string {
	for _, record := range records {
		if recordString(record, "type") != "assistant" {
			continue
		}
		for _, block := range messageBlocks(record) {
			if typed, ok := block.(map[string]any); ok && recordString(typed, "type") == "text" {
				return recordString(typed, "text")
			}
		}
	}
	return ""
}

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
// the rest (the assistant record and the `last-prompt` record the title resolves from) when it
// ends. Every timestamp is this turn's, so the worker's last-activity derivation resolves.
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

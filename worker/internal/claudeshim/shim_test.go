package claudeshim

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// headlessArgv is the preamble every headless argv opens with (buildArgv,
// worker/internal/headless/process.go), plus whatever the caller adds. Even a session with no
// create-supplied knobs carries more than this — buildArgv appends `--settings` unless cross-session
// messaging is enabled — so the callers pass that flag in themselves.
func headlessArgv(extra ...string) []string {
	argv := []string{
		"claude",
		"--print",
		"--verbose",
		"--dangerously-skip-permissions",
		"--input-format", "stream-json",
		"--output-format", "stream-json",
		"--include-partial-messages",
	}
	return append(argv, extra...)
}

// envelope is the one stream-json user message a turn writes to stdin (userEnvelope).
func envelope(prompt string) string {
	body, err := json.Marshal(map[string]any{
		"type":    "user",
		"message": map[string]any{"role": "user", "content": prompt},
	})
	if err != nil {
		panic(err)
	}
	return string(body) + "\n"
}

// shimRun is one in-process run: the injected world plus what it wrote.
type shimRun struct {
	opts    Options
	stdout  bytes.Buffer
	stderr  bytes.Buffer
	home    string
	cwd     string
	logPath string
}

// newRun builds a run in a temporary home and cwd, with the log on and no hooks registered.
func newRun(t *testing.T, argv []string, stdin string) *shimRun {
	t.Helper()
	run := &shimRun{home: t.TempDir(), cwd: t.TempDir(), logPath: filepath.Join(t.TempDir(), "shim.jsonl")}
	run.opts = Options{
		Args:   argv,
		Stdin:  strings.NewReader(stdin),
		Stdout: &run.stdout,
		Stderr: &run.stderr,
		Env: []string{
			"HOME=" + run.home,
			logEnvVar + "=" + run.logPath,
			envIDVar + "=pvginkel-shim-test",
		},
		Cwd:                 run.cwd,
		Pid:                 4242,
		ManagedSettingsPath: filepath.Join(t.TempDir(), "managed-settings.json"),
	}
	return run
}

func (r *shimRun) events(t *testing.T) []map[string]any {
	t.Helper()
	return decodeLines(t, r.stdout.String())
}

func (r *shimRun) logLines(t *testing.T) []map[string]any {
	t.Helper()
	body, err := os.ReadFile(r.logPath)
	if err != nil {
		t.Fatalf("reading the shim log: %v", err)
	}
	return decodeLines(t, string(body))
}

func (r *shimRun) transcript(t *testing.T, sessionID string) []map[string]any {
	t.Helper()
	path := filepath.Join(r.home, ".claude", "projects", encodeCwd(r.cwd), sessionID+".jsonl")
	body, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading the transcript: %v", err)
	}
	return decodeLines(t, string(body))
}

func decodeLines(t *testing.T, body string) []map[string]any {
	t.Helper()
	var records []map[string]any
	for i, line := range strings.Split(strings.TrimSuffix(body, "\n"), "\n") {
		if strings.TrimSpace(line) == "" {
			continue
		}
		var record map[string]any
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatalf("line %d is not JSON (%v): %s", i+1, err, line)
		}
		records = append(records, record)
	}
	return records
}

// eventsOf returns the events of one type/subtype, "" matching any subtype.
func eventsOf(events []map[string]any, typ, subtype string) []map[string]any {
	var found []map[string]any
	for _, event := range events {
		if recordString(event, "type") == typ && (subtype == "" || recordString(event, "subtype") == subtype) {
			found = append(found, event)
		}
	}
	return found
}

func logEventsOf(lines []map[string]any, event string) []map[string]any {
	var found []map[string]any
	for _, line := range lines {
		if recordString(line, "event") == event {
			found = append(found, line)
		}
	}
	return found
}

// assistantText is the text of an assistant event's first text block.
func assistantText(event map[string]any) string {
	for _, block := range messageBlocks(event) {
		if typed, ok := block.(map[string]any); ok && recordString(typed, "type") == "text" {
			return recordString(typed, "text")
		}
	}
	return ""
}

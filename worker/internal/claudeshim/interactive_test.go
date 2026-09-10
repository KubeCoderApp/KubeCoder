package claudeshim

import (
	"io"
	"os"
	"path/filepath"
	"strconv"
	"testing"
	"time"
)

// interactiveArgv is BuildClaudeCommand's inner `claude` line (worker/internal/setup/claude.go) as
// argv: the fresh launch when sessionID is empty, the resume otherwise, carrying the nudge when one
// is passed.
func interactiveArgv(sessionID, nudge string) []string {
	argv := []string{"claude"}
	if sessionID != "" {
		argv = append(argv, "--resume", sessionID)
	}
	argv = append(argv, "--dangerously-skip-permissions")
	if nudge != "" {
		argv = append(argv, nudge)
	}
	return argv
}

// sessionID is the id the run stamped on its log lines. Interactive mode writes nothing to stdout,
// so the log is where a test reads the id off the run itself rather than out of an artefact it wrote.
func (r *shimRun) sessionID(t *testing.T) string {
	t.Helper()
	for _, line := range r.logLines(t) {
		if id := recordString(line, "session_id"); id != "" {
			return id
		}
	}
	t.Fatal("no log line carries a session id")
	return ""
}

// recordingHook is a hook command that appends its stdin, as one JSON line, to path.
func recordingHook(path string) string {
	return "{ cat; echo; } >> " + path
}

func readRecords(t *testing.T, path string) []map[string]any {
	t.Helper()
	body, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("the hook that writes %s did not run: %v", path, err)
	}
	return decodeLines(t, string(body))
}

func recordsOf(records []map[string]any, kind string) []map[string]any {
	var found []map[string]any
	for _, record := range records {
		if recordString(record, "type") == kind {
			found = append(found, record)
		}
	}
	return found
}

// TestInteractiveStartWritesTheArtefactsBeforeTheHookRuns pins the session-start contract and its
// order: the status file the worker's activity reader matches on and a transcript both exist by the
// time the SessionStart hook — the worker's own session reporter, in production — runs, and the
// status file is gone once the process ends.
func TestInteractiveStartWritesTheArtefactsBeforeTheHookRuns(t *testing.T) {
	run := newRun(t, interactiveArgv("", ""), "")
	statusCopy := filepath.Join(t.TempDir(), "status.json")
	transcriptList := filepath.Join(t.TempDir(), "transcripts")
	registerHook(t, run.opts.ManagedSettingsPath, hookEventSessionStart,
		`cp "$HOME"/.claude/sessions/*.json `+statusCopy+` && ls "$HOME"/.claude/projects/*/ > `+transcriptList)

	if status := RunInteractive(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}
	if run.stdout.Len() != 0 {
		t.Errorf("interactive mode wrote to stdout: %s", run.stdout.String())
	}

	sessionID := run.sessionID(t)
	live := readRecords(t, statusCopy)[0]
	if got := recordString(live, "sessionId"); got != sessionID {
		t.Errorf("the status file is keyed by %q, want this session's %q", got, sessionID)
	}
	if got := recordString(live, "status"); got != "idle" {
		t.Errorf("status = %q, want the capture's idle", got)
	}
	if got := recordString(live, "cwd"); got != run.cwd {
		t.Errorf("cwd = %q, want %q", got, run.cwd)
	}
	if pid, ok := live["pid"].(float64); !ok || int(pid) != run.opts.Pid {
		t.Errorf("pid = %v, want this process's %d", live["pid"], run.opts.Pid)
	}

	listed, err := os.ReadFile(transcriptList)
	if err != nil || len(listed) == 0 {
		t.Errorf("the hook found no transcript: %v %q", err, listed)
	}

	if entries, err := os.ReadDir(filepath.Join(run.home, ".claude", claudeStatusSubdir)); err != nil {
		t.Fatalf("reading the status directory: %v", err)
	} else if len(entries) != 0 {
		t.Errorf("the status file outlived the run: %v", entries[0].Name())
	}
}

// TestInteractiveTurnsAppendPairsAndRunTheirHooks: each line on stdin is a turn — the two
// turn-boundary hooks the worker registers around a user/assistant pair appended to the transcript
// the session opened with, whose one-off bookkeeping records are not repeated.
func TestInteractiveTurnsAppendPairsAndRunTheirHooks(t *testing.T) {
	run := newRun(t, interactiveArgv("", ""), "first\nsecond\n")
	submitted := filepath.Join(t.TempDir(), "submitted.jsonl")
	stopped := filepath.Join(t.TempDir(), "stopped.jsonl")
	registerHook(t, claudeSettingsPath(run.home), hookEventUserPromptSubmit, recordingHook(submitted))
	registerHook(t, run.opts.ManagedSettingsPath, hookEventStop, recordingHook(stopped))

	if status := RunInteractive(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}

	transcript := run.transcript(t, run.sessionID(t))
	// The capture re-asserts the mode/permission-mode/latch/bridge-session state inside its turn as
	// well as at the start, so what a turn append must not repeat is the start-only record.
	if got := len(recordsOf(transcript, "file-history-snapshot")); got != 1 {
		t.Errorf("the session's start-only bookkeeping was written %d times, want once", got)
	}
	users := recordsOf(transcript, "user")
	if len(users) != 3 {
		t.Fatalf("%d user records, want the session's own plus one per line", len(users))
	}
	for i, want := range []string{"first", "second"} {
		message, _ := users[i+1]["message"].(map[string]any)
		if got, _ := message["content"].(string); got != want {
			t.Errorf("turn %d's user record carries %q, want %q", i+1, got, want)
		}
	}
	if got := len(recordsOf(transcript, "assistant")); got != 3 {
		t.Errorf("%d assistant records, want one per user record", got)
	}

	prompts, stops := readRecords(t, submitted), readRecords(t, stopped)
	if len(prompts) != 2 || len(stops) != 2 {
		t.Fatalf("%d UserPromptSubmit and %d Stop runs, want one of each per turn", len(prompts), len(stops))
	}
	answer := assistantTextOf(transcript)
	for i, want := range []string{"first", "second"} {
		if got := recordString(prompts[i], "prompt"); got != want {
			t.Errorf("the UserPromptSubmit hook was told the prompt was %q, want %q", got, want)
		}
		if got := recordString(prompts[i], "hook_event_name"); got != hookEventUserPromptSubmit {
			t.Errorf("hook_event_name = %q, want %q", got, hookEventUserPromptSubmit)
		}
		if got := recordString(stops[i], "last_assistant_message"); got != answer {
			t.Errorf("the Stop hook was told the answer was %q, want the transcript's %q", got, answer)
		}
		if got := recordString(stops[i], "prompt_id"); got != recordString(prompts[i], "prompt_id") {
			t.Errorf("the turn's two hooks report different prompt ids: %q and %q",
				recordString(prompts[i], "prompt_id"), got)
		}
	}

	lines := run.logLines(t)
	if got := len(logEventsOf(lines, "stdin")); got != 2 {
		t.Errorf("%d stdin log lines, want one per typed line", got)
	}
	if got := len(logEventsOf(lines, "hook")); got != 4 {
		t.Errorf("%d hook log lines, want the two turn-boundary hooks of each turn", got)
	}
	for _, line := range lines {
		if got := recordString(line, "mode"); got != string(modeInteractive) {
			t.Errorf("a %s line reports mode %q, want %q", recordString(line, "event"), got, modeInteractive)
		}
	}
}

// TestInteractiveResumeCarriesTheNudge: a resumed session keeps the id `--resume` names, appends to
// that session's transcript, and lands the launch line's positional prompt — the restore nudge — as
// its user turn, with the SessionStart hook told it is a resume.
func TestInteractiveResumeCarriesTheNudge(t *testing.T) {
	const nudge = "Automated platform notice: your environment was restarted mid-task"
	run := newRun(t, interactiveArgv("sid-1", nudge), "")
	payload := filepath.Join(t.TempDir(), "session-start.json")
	registerHook(t, claudeSettingsPath(run.home), hookEventSessionStart, recordingHook(payload))

	if status := RunInteractive(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}

	if got := run.sessionID(t); got != "sid-1" {
		t.Errorf("session id = %q, want the resumed %q", got, "sid-1")
	}
	users := recordsOf(run.transcript(t, "sid-1"), "user")
	message, _ := users[0]["message"].(map[string]any)
	if got, _ := message["content"].(string); got != nudge {
		t.Errorf("the resumed session's user record carries %q, want the nudge", got)
	}

	started := readRecords(t, payload)[0]
	if got := recordString(started, "source"); got != hookSourceResume {
		t.Errorf("source = %q, want %q", got, hookSourceResume)
	}
	if _, ok := started["seconds_since_last_response"]; !ok {
		t.Error("the resume payload is missing the fields only the resume capture carries")
	}
	if got := recordString(started, "transcript_path"); got != filepath.Join(
		run.home, ".claude", "projects", encodeCwd(run.cwd), "sid-1.jsonl") {
		t.Errorf("transcript_path = %q, want the resumed session's transcript", got)
	}
}

// TestInteractiveInterruptEndsTheRun: under tmux stdin is the pane's tty and never reaches EOF, so
// SIGHUP is what ends a session — and the status file goes with it.
func TestInteractiveInterruptEndsTheRun(t *testing.T) {
	run := newRun(t, interactiveArgv("", ""), "")
	reader, writer := io.Pipe()
	defer writer.Close()
	interrupt := make(chan struct{})
	run.opts.Stdin = reader
	run.opts.Interrupt = interrupt

	done := make(chan int, 1)
	go func() { done <- RunInteractive(run.opts) }()

	statusPath := filepath.Join(run.home, ".claude", claudeStatusSubdir, strconv.Itoa(run.opts.Pid)+".json")
	waitFor(t, "the session's status file", func() bool {
		_, err := os.Stat(statusPath)
		return err == nil
	})
	close(interrupt)

	select {
	case status := <-done:
		if status != 0 {
			t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the run did not end on the interrupt")
	}
	if _, err := os.Stat(statusPath); !os.IsNotExist(err) {
		t.Errorf("the status file outlived the interrupt: %v", err)
	}
}

// TestInteractiveRejectsTheHeadlessArgv is the strict argv's other half: the mode a caller asks for
// has to be the one argv selects, or the run exits 2 leaving the log's start/exit pair behind.
func TestInteractiveRejectsTheHeadlessArgv(t *testing.T) {
	run := newRun(t, headlessArgv(), "")
	if status := RunInteractive(run.opts); status != 2 {
		t.Fatalf("status = %d, want 2", status)
	}
	if run.stderr.Len() == 0 {
		t.Error("the rejected argv left no reason on stderr")
	}
	lines := run.logLines(t)
	if len(logEventsOf(lines, "start")) != 1 || len(logEventsOf(lines, "exit")) != 1 {
		t.Errorf("the log holds %d lines, want a start and an exit", len(lines))
	}
}

// waitFor blocks until condition holds, failing the test if it never does. It is the one place this
// suite polls: an interactive run has no stdout to synchronise on.
func waitFor(t *testing.T, what string, condition func() bool) {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for !condition() {
		if time.Now().After(deadline) {
			t.Fatalf("%s never appeared", what)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

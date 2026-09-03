package claudeshim

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// TestLogRecordsEveryEvent walks one turn's log: the field set requirement 5 fixes on every line,
// and the whole event set — start with the argv and the environment subset, hook, stdin, one stdout
// line per emitted event, exit.
func TestLogRecordsEveryEvent(t *testing.T) {
	run := newRun(t, headlessArgv(), envelope("count the beans"))
	record := filepath.Join(t.TempDir(), "hook.json")
	registerHook(t, claudeSettingsPath(run.home), hookEventSessionStart,
		writeHook(t, t.TempDir(), "home", record))

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}

	lines := run.logLines(t)
	sessionID := sessionIDOf(t, run.events(t))
	for i, line := range lines {
		for _, field := range []string{"ts", "pid", "mode", "env_id", "session_id", "cwd", "event"} {
			if _, ok := line[field]; !ok {
				t.Fatalf("log line %d has no %s: %v", i+1, field, line)
			}
		}
		if _, err := time.Parse(time.RFC3339, recordString(line, "ts")); err != nil {
			t.Errorf("log line %d has an unparseable ts %q", i+1, recordString(line, "ts"))
		}
		if got, want := line["pid"], float64(run.opts.Pid); got != want {
			t.Errorf("log line %d pid = %v, want %v", i+1, got, want)
		}
		if got := recordString(line, "mode"); got != string(modeHeadless) {
			t.Errorf("log line %d mode = %q, want %q", i+1, got, modeHeadless)
		}
		if got := recordString(line, "env_id"); got != "pvginkel-shim-test" {
			t.Errorf("log line %d env_id = %q", i+1, got)
		}
		if got := recordString(line, "session_id"); got != sessionID {
			t.Errorf("log line %d session_id = %q, want %q", i+1, got, sessionID)
		}
		if got := recordString(line, "cwd"); got != run.cwd {
			t.Errorf("log line %d cwd = %q, want %q", i+1, got, run.cwd)
		}
	}

	starts := logEventsOf(lines, "start")
	if len(starts) != 1 {
		t.Fatalf("got %d start lines, want 1", len(starts))
	}
	var argv []string
	if err := remarshal(starts[0]["argv"], &argv); err != nil {
		t.Fatalf("the start line's argv: %v", err)
	}
	if strings.Join(argv, " ") != strings.Join(run.opts.Args, " ") {
		t.Errorf("start argv = %v, want the full %v", argv, run.opts.Args)
	}
	var env map[string]string
	if err := remarshal(starts[0]["env"], &env); err != nil {
		t.Fatalf("the start line's env: %v", err)
	}
	if env["HOME"] != run.home || env[envIDVar] != "pvginkel-shim-test" || env[logEnvVar] != run.logPath {
		t.Errorf("start env = %v, want the subset the worker sets", env)
	}
	if _, ok := env["CLAUDECODE"]; ok {
		t.Error("the start line records a variable that is not set")
	}

	if got := len(logEventsOf(lines, "hook")); got != 1 {
		t.Errorf("got %d hook lines, want 1", got)
	}
	stdins := logEventsOf(lines, "stdin")
	if len(stdins) != 1 || recordString(stdins[0], "text") != "count the beans" {
		t.Errorf("stdin lines = %v, want the prompt", stdins)
	}
	stdouts := logEventsOf(lines, "stdout")
	if got, want := len(stdouts), len(run.events(t)); got != want {
		t.Fatalf("got %d stdout lines, want one per emitted event (%d)", got, want)
	}
	if got := recordString(stdouts[len(stdouts)-1], "stream_type"); got != "result" {
		t.Errorf("the last stdout line records a %q, want the result", got)
	}
	exits := logEventsOf(lines, "exit")
	if len(exits) != 1 || exits[0]["status"] != float64(0) {
		t.Errorf("exit lines = %v, want one at status 0", exits)
	}
	if recordString(lines[0], "event") != "start" || recordString(lines[len(lines)-1], "event") != "exit" {
		t.Error("the log does not open on start and close on exit")
	}
}

// TestNoLogWhenUnset: an unset CLAUDE_SHIM_LOG means no log at all, not an empty file.
func TestNoLogWhenUnset(t *testing.T) {
	run := newRun(t, headlessArgv(), envelope("hello"))
	run.opts.Env = []string{"HOME=" + run.home}

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}
	if _, err := os.Stat(run.logPath); !os.IsNotExist(err) {
		t.Errorf("a log was written with %s unset (%v)", logEnvVar, err)
	}
}

// TestUnopenableLogIsReported: a log the shim cannot open is a startup failure, not a silent run.
func TestUnopenableLogIsReported(t *testing.T) {
	run := newRun(t, headlessArgv(), envelope("hello"))
	run.opts.Env = []string{"HOME=" + run.home, logEnvVar + "=" + filepath.Join(run.home, "no-such-dir", "shim.jsonl")}

	if status := RunHeadless(run.opts); status != 1 {
		t.Fatalf("status = %d, want 1", status)
	}
	if !strings.Contains(run.stderr.String(), logEnvVar) {
		t.Errorf("stderr does not name the variable: %q", run.stderr.String())
	}
}

// TestTwoShimsInterleaveWholeLines: both shim processes of one environment append to the same file,
// so every line must survive whole — the property the single append per line buys.
func TestTwoShimsInterleaveWholeLines(t *testing.T) {
	logPath := filepath.Join(t.TempDir(), "shim.jsonl")
	stdin := strings.Repeat(envelope("count the beans"), 4)

	var wg sync.WaitGroup
	for _, pid := range []int{111, 222} {
		wg.Add(1)
		go func(pid int) {
			defer wg.Done()
			var stdout, stderr bytes.Buffer
			opts := Options{
				Args:                headlessArgv(),
				Stdin:               strings.NewReader(stdin),
				Stdout:              &stdout,
				Stderr:              &stderr,
				Env:                 []string{"HOME=" + t.TempDir(), logEnvVar + "=" + logPath},
				Cwd:                 t.TempDir(),
				Pid:                 pid,
				ManagedSettingsPath: filepath.Join(t.TempDir(), "managed-settings.json"),
			}
			if status := RunHeadless(opts); status != 0 {
				t.Errorf("pid %d: status = %d, want 0: %s", pid, status, stderr.String())
			}
		}(pid)
	}
	wg.Wait()

	body, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("reading the shared log: %v", err)
	}
	pids := map[float64]int{}
	for i, line := range strings.Split(strings.TrimSuffix(string(body), "\n"), "\n") {
		var record map[string]any
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatalf("line %d of the shared log is torn: %s", i+1, line)
		}
		pid, _ := record["pid"].(float64)
		pids[pid]++
	}
	if len(pids) != 2 || pids[111] == 0 || pids[222] == 0 {
		t.Errorf("the shared log holds lines from %v, want both shims", pids)
	}
}

// remarshal decodes a decoded JSON value into a typed one.
func remarshal(value any, into any) error {
	body, err := json.Marshal(value)
	if err != nil {
		return err
	}
	return json.Unmarshal(body, into)
}

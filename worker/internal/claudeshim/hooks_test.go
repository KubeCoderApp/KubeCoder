package claudeshim

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// writeHook writes an executable hook script that copies its stdin to record and prints a line, and
// returns its path.
func writeHook(t *testing.T, dir, name, record string) string {
	t.Helper()
	path := filepath.Join(dir, name)
	script := "#!/bin/sh\ncat > " + record + "\necho ran-" + name + "\n"
	if err := os.WriteFile(path, []byte(script), 0o755); err != nil {
		t.Fatalf("writing the hook script: %v", err)
	}
	return path
}

// registerHook writes a settings file registering one command hook for an event, in the shape
// hookRegistration builds (worker/internal/setup/claude.go).
func registerHook(t *testing.T, path, event, command string) {
	t.Helper()
	body, err := json.Marshal(map[string]any{
		"hooks": map[string]any{
			event: []any{map[string]any{
				"hooks": []any{map[string]any{"type": "command", "command": command}},
			}},
		},
	})
	if err != nil {
		t.Fatalf("marshalling the settings: %v", err)
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatalf("creating the settings directory: %v", err)
	}
	if err := os.WriteFile(path, body, 0o644); err != nil {
		t.Fatalf("writing the settings: %v", err)
	}
}

// TestSessionStartHooksRunInBothScopes: `hooks` is a list-type settings key whose scopes merge, so
// a registration in the managed file and one in the home both run — each with the captured stdin
// shape, each reported through the pair the real binary emits and a line in the log.
func TestSessionStartHooksRunInBothScopes(t *testing.T) {
	run := newRun(t, headlessArgv(), envelope("hello"))
	scripts := t.TempDir()
	records := t.TempDir()

	managedRecord := filepath.Join(records, "managed.json")
	homeRecord := filepath.Join(records, "home.json")
	registerHook(t, run.opts.ManagedSettingsPath, hookEventSessionStart,
		writeHook(t, scripts, "managed", managedRecord))
	registerHook(t, claudeSettingsPath(run.home), hookEventSessionStart,
		writeHook(t, scripts, "home", homeRecord))

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}

	events := run.events(t)
	sessionID := sessionIDOf(t, events)
	for _, record := range []string{managedRecord, homeRecord} {
		body, err := os.ReadFile(record)
		if err != nil {
			t.Fatalf("the hook that writes %s did not run: %v", record, err)
		}
		var payload map[string]any
		if err := json.Unmarshal(body, &payload); err != nil {
			t.Fatalf("the hook's stdin is not JSON: %v", err)
		}
		if got := recordString(payload, "hook_event_name"); got != hookEventSessionStart {
			t.Errorf("hook_event_name = %q, want %q", got, hookEventSessionStart)
		}
		if got := recordString(payload, "source"); got != hookSourceStartup {
			t.Errorf("source = %q, want %q", got, hookSourceStartup)
		}
		if got := recordString(payload, "session_id"); got != sessionID {
			t.Errorf("hook session_id = %q, want the session's %q", got, sessionID)
		}
		if got := recordString(payload, "cwd"); got != run.cwd {
			t.Errorf("hook cwd = %q, want %q", got, run.cwd)
		}
		want := filepath.Join(run.home, ".claude", "projects", encodeCwd(run.cwd), sessionID+".jsonl")
		if got := recordString(payload, "transcript_path"); got != want {
			t.Errorf("hook transcript_path = %q, want %q", got, want)
		}
	}

	// The captured stream opens with the pair, before init: so does this one, one pair per hook.
	started := eventsOf(events, "system", "hook_started")
	responses := eventsOf(events, "system", "hook_response")
	if len(started) != 2 || len(responses) != 2 {
		t.Fatalf("got %d hook_started and %d hook_response events, want two of each", len(started), len(responses))
	}
	if recordString(events[0], "subtype") != "hook_started" || recordString(events[1], "subtype") != "hook_response" {
		t.Errorf("the stream does not open with a hook pair: %q, %q",
			recordString(events[0], "subtype"), recordString(events[1], "subtype"))
	}
	for i, response := range responses {
		if got := recordString(response, "hook_name"); got != hookEventSessionStart+":"+hookSourceStartup {
			t.Errorf("hook_name = %q, want the event and source", got)
		}
		if got, want := response["exit_code"], float64(0); got != want {
			t.Errorf("exit_code = %v, want %v", got, want)
		}
		if recordString(response, "hook_id") != recordString(started[i], "hook_id") {
			t.Error("the response does not carry its hook_started's id")
		}
		if recordString(response, "stdout") == "" {
			t.Error("the response carries none of the hook's output")
		}
	}

	hooks := logEventsOf(run.logLines(t), "hook")
	if len(hooks) != 2 {
		t.Fatalf("the log records %d hook runs, want 2", len(hooks))
	}
	for _, line := range hooks {
		if got, want := line["hook_status"], float64(0); got != want {
			t.Errorf("logged hook_status = %v, want %v", got, want)
		}
		if recordString(line, "hook_response") == "" {
			t.Error("the logged hook run carries no response")
		}
		if got := recordString(line, "hook_source"); got != hookSourceStartup {
			t.Errorf("logged hook_source = %q, want %q", got, hookSourceStartup)
		}
	}
}

// TestSessionStartHookResumeSource: a resumed session runs the hooks with the resume body, whose
// captured extra fields stand.
func TestSessionStartHookResumeSource(t *testing.T) {
	const sessionID = "11111111-2222-4333-8444-555555555555"
	run := newRun(t, headlessArgv("--resume", sessionID), envelope("carry on"))
	record := filepath.Join(t.TempDir(), "hook.json")
	registerHook(t, claudeSettingsPath(run.home), hookEventSessionStart,
		writeHook(t, t.TempDir(), "home", record))

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}

	body, err := os.ReadFile(record)
	if err != nil {
		t.Fatalf("the hook did not run: %v", err)
	}
	var payload map[string]any
	if err := json.Unmarshal(body, &payload); err != nil {
		t.Fatalf("the hook's stdin is not JSON: %v", err)
	}
	if got := recordString(payload, "source"); got != hookSourceResume {
		t.Errorf("source = %q, want %q", got, hookSourceResume)
	}
	if got := recordString(payload, "session_id"); got != sessionID {
		t.Errorf("session_id = %q, want the resumed %q", got, sessionID)
	}
	if _, ok := payload["seconds_since_last_response"]; !ok {
		t.Error("the resume body lost the captured fields beside source")
	}
}

// TestFailingHookDoesNotEndTheSession: a hook that exits non-zero is reported with its status and
// its stderr, and the turn runs anyway.
func TestFailingHookDoesNotEndTheSession(t *testing.T) {
	run := newRun(t, headlessArgv(), envelope("hello"))
	path := filepath.Join(t.TempDir(), "failing")
	if err := os.WriteFile(path, []byte("#!/bin/sh\necho boom >&2\nexit 3\n"), 0o755); err != nil {
		t.Fatalf("writing the hook script: %v", err)
	}
	registerHook(t, claudeSettingsPath(run.home), hookEventSessionStart, path)

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}

	events := run.events(t)
	responses := eventsOf(events, "system", "hook_response")
	if len(responses) != 1 {
		t.Fatalf("got %d hook_response events, want 1", len(responses))
	}
	if got, want := responses[0]["exit_code"], float64(3); got != want {
		t.Errorf("exit_code = %v, want %v", got, want)
	}
	if got := recordString(responses[0], "stderr"); got != "boom\n" {
		t.Errorf("stderr = %q, want the hook's own", got)
	}
	if len(eventsOf(events, "result", "")) != 1 {
		t.Error("the turn did not run after the failing hook")
	}
}

// TestNoHooksNoHookEvents: with nothing registered the stream opens on init.
func TestNoHooksNoHookEvents(t *testing.T) {
	run := newRun(t, headlessArgv(), envelope("hello"))

	if status := RunHeadless(run.opts); status != 0 {
		t.Fatalf("status = %d, want 0: %s", status, run.stderr.String())
	}
	events := run.events(t)
	if len(eventsOf(events, "system", "hook_started")) != 0 {
		t.Error("a hook pair was emitted for a run with no hooks registered")
	}
	if got := recordString(events[0], "subtype"); got != "init" {
		t.Errorf("the stream opens on %q, want init", got)
	}
}

package claudeshim

import (
	"strings"
	"testing"
)

// TestArgvTablesAccepted pins the two tables the worker emits today: the interactive launch line
// (BuildClaudeCommand, worker/internal/setup/claude.go) in every form it takes — fresh, resumed,
// nudged, and carrying a granted environment's fleet MCP registration — and buildArgv's list
// (worker/internal/headless/process.go) with every knob a create field can add.
func TestArgvTablesAccepted(t *testing.T) {
	cases := []struct {
		name      string
		argv      []string
		mode      mode
		sessionID string
		prompt    string
	}{
		{
			name: "interactive launch",
			argv: []string{"claude", "--dangerously-skip-permissions"},
			mode: modeInteractive,
		},
		{
			name:      "interactive resume",
			argv:      []string{"claude", "--resume", "sid-1", "--dangerously-skip-permissions"},
			mode:      modeInteractive,
			sessionID: "sid-1",
		},
		{
			name:      "interactive resume with the nudge",
			argv:      []string{"claude", "--resume", "sid-1", "--dangerously-skip-permissions", "carry on"},
			mode:      modeInteractive,
			sessionID: "sid-1",
			prompt:    "carry on",
		},
		{
			name: "interactive launch with the fleet registration",
			argv: []string{"claude", "--mcp-config", "/etc/claude-code/fleet-mcp.json", "--dangerously-skip-permissions"},
			mode: modeInteractive,
		},
		{
			name:      "interactive resume with the fleet registration and the nudge",
			argv:      []string{"claude", "--mcp-config", "/etc/claude-code/fleet-mcp.json", "--resume", "sid-1", "--dangerously-skip-permissions", "carry on"},
			mode:      modeInteractive,
			sessionID: "sid-1",
			prompt:    "carry on",
		},
		{
			name: "headless turn",
			argv: headlessArgv("--settings", `{"crossSessionInbound":"refuse"}`),
			mode: modeHeadless,
		},
		{
			name: "headless turn with every knob",
			argv: headlessArgv(
				"--resume", "sid-2",
				"--agent", "explore",
				"--model", "haiku",
				"--effort", "high",
				"--disable-slash-commands",
				"--strict-mcp-config",
				"--settings", `{"crossSessionInbound":"refuse"}`,
				"--mcp-config", "/tmp/one.json",
				"--mcp-config", "/tmp/two.json",
			),
			mode:      modeHeadless,
			sessionID: "sid-2",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			inv, err := parseArgv(tc.argv)
			if err != nil {
				t.Fatalf("argv rejected: %v", err)
			}
			if inv.mode != tc.mode {
				t.Errorf("mode = %q, want %q", inv.mode, tc.mode)
			}
			if inv.sessionID != tc.sessionID {
				t.Errorf("sessionID = %q, want %q", inv.sessionID, tc.sessionID)
			}
			if inv.prompt != tc.prompt {
				t.Errorf("prompt = %q, want %q", inv.prompt, tc.prompt)
			}
		})
	}
}

// TestArgvOutsideTheTablesRejected is the strictness the gate rests on: an argv the worker does not
// emit today is rejected rather than tolerated, so a worker-side argv change that forgets the shim
// turns the end-to-end tests red.
func TestArgvOutsideTheTablesRejected(t *testing.T) {
	cases := []struct {
		name string
		argv []string
	}{
		{"unknown flag", headlessArgv("--fast-mode")},
		{"the user's messages replayed", headlessArgv("--replay-user-messages")},
		{"unknown interactive flag", []string{"claude", "--dangerously-skip-permissions", "--continue"}},
		{"joined value form", headlessArgv("--model=haiku")},
		{"value flag with nothing after it", headlessArgv("--model")},
		{"headless flag on the interactive line", []string{"claude", "--dangerously-skip-permissions", "--verbose"}},
		{"positional in headless mode", headlessArgv("do the thing")},
		{"two positionals", []string{"claude", "--dangerously-skip-permissions", "one", "two"}},
		{"empty argv", nil},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := parseArgv(tc.argv); err == nil {
				t.Fatalf("argv %v was accepted", tc.argv)
			}
		})
	}
}

// TestUnrecognisedFlagExitsTwo pins what a rejected argv leaves behind: status 2, the reason on
// stderr, nothing on stdout, and a start and an exit line in the log.
func TestUnrecognisedFlagExitsTwo(t *testing.T) {
	run := newRun(t, headlessArgv("--fast-mode"), "")

	if status := RunHeadless(run.opts); status != 2 {
		t.Fatalf("status = %d, want 2", status)
	}
	if !strings.Contains(run.stderr.String(), "--fast-mode") {
		t.Errorf("stderr does not name the flag: %q", run.stderr.String())
	}
	if run.stdout.Len() != 0 {
		t.Errorf("stdout = %q, want nothing", run.stdout.String())
	}

	lines := run.logLines(t)
	if len(lines) != 2 {
		t.Fatalf("log has %d lines, want a start and an exit: %v", len(lines), lines)
	}
	if got := recordString(lines[0], "event"); got != "start" {
		t.Errorf("first log event = %q, want start", got)
	}
	argv, _ := lines[0]["argv"].([]any)
	if len(argv) != len(run.opts.Args) {
		t.Errorf("start line records %d argv entries, want %d", len(argv), len(run.opts.Args))
	}
	if got := recordString(lines[1], "event"); got != "exit" {
		t.Errorf("second log event = %q, want exit", got)
	}
	if got := lines[1]["status"]; got != float64(2) {
		t.Errorf("exit status = %v, want 2", got)
	}
}

// TestInteractiveArgvIsNotHeadless: the headless runner takes the `--print` table only.
func TestInteractiveArgvIsNotHeadless(t *testing.T) {
	run := newRun(t, []string{"claude", "--dangerously-skip-permissions"}, "")

	if status := RunHeadless(run.opts); status != 2 {
		t.Fatalf("status = %d, want 2", status)
	}
	if !strings.Contains(run.stderr.String(), "--print") {
		t.Errorf("stderr does not say what is missing: %q", run.stderr.String())
	}
}

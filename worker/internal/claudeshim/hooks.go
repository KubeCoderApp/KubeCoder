package claudeshim

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
)

// The settings keys whose command hooks the shim runs. The worker registers its session reporter on
// SessionStart and its activity signaller on both turn-boundary events
// (worker/internal/setup/claude.go).
const (
	hookEventSessionStart     = "SessionStart"
	hookEventUserPromptSubmit = "UserPromptSubmit"
	hookEventStop             = "Stop"
)

const (
	hookSourceStartup = "startup"
	hookSourceResume  = "resume"
)

// hookRun is what one command hook did: how it ended and what it said.
type hookRun struct {
	status int
	stdout string
	stderr string
}

// settingsHooks is a settings file's hook registrations, reduced to what the shim runs: per event,
// groups of entries, of which the `command` ones are commands (hookRegistration, setup/claude.go).
type settingsHooks struct {
	Hooks map[string][]struct {
		Hooks []struct {
			Type    string `json:"type"`
			Command string `json:"command"`
		} `json:"hooks"`
	} `json:"hooks"`
}

// hookCommands returns the commands registered for one event across the settings files, in the
// order given. `hooks` is a list-type settings key whose scopes MERGE additively rather than the
// highest scope winning, so a registration in each file runs (setup/claude.go). A file that is not
// there registers nothing; one that cannot be read or parsed is reported on stderr and skipped.
func hookCommands(paths []string, event string, stderr io.Writer) []string {
	var commands []string
	for _, path := range paths {
		body, err := os.ReadFile(path)
		if err != nil {
			if !os.IsNotExist(err) {
				fmt.Fprintf(stderr, "claude: cannot read %s: %v\n", path, err)
			}
			continue
		}
		var settings settingsHooks
		if err := json.Unmarshal(body, &settings); err != nil {
			fmt.Fprintf(stderr, "claude: cannot parse %s: %v\n", path, err)
			continue
		}
		for _, group := range settings.Hooks[event] {
			for _, entry := range group.Hooks {
				if entry.Type == "command" && entry.Command != "" {
					commands = append(commands, entry.Command)
				}
			}
		}
	}
	return commands
}

// hookSettingsPaths are the two files hook discovery reads, in scope order: the container-local
// managed settings, then the home's own.
func (s *shim) hookSettingsPaths() []string {
	return []string{s.opts.ManagedSettingsPath, claudeSettingsPath(s.home)}
}

// runHook runs one command hook with the payload on its stdin. Claude Code runs a `type: command`
// hook through a shell, so the shim does too — the worker's registrations are absolute script paths
// either way. A hook that cannot be started at all is recorded with its start error as its stderr.
func (s *shim) runHook(command string, payload []byte) hookRun {
	cmd := exec.Command("/bin/sh", "-c", command)
	cmd.Dir = s.opts.Cwd
	cmd.Env = s.opts.Env
	cmd.Stdin = bytes.NewReader(payload)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr

	err := cmd.Run()
	run := hookRun{status: -1, stdout: stdout.String(), stderr: stderr.String()}
	if cmd.ProcessState != nil {
		run.status = cmd.ProcessState.ExitCode()
	} else if err != nil {
		run.stderr += err.Error()
	}
	return run
}

// hookPayload renders one hook's stdin from the capture of that hook's shape: the three identifiers
// are this run's, the fields set carries are this call's, and everything else the captured body
// holds stands.
func (s *shim) hookPayload(golden string, set map[string]any) ([]byte, error) {
	records, err := goldenRecords(golden)
	if err != nil {
		return nil, err
	}
	payload := records[0]
	payload["session_id"] = s.sessionID
	payload["transcript_path"] = s.transcriptPath()
	payload["cwd"] = s.opts.Cwd
	for key, value := range set {
		payload[key] = value
	}
	return marshalRecord(payload)
}

// sessionStartPayload renders the SessionStart hook's stdin for a startup or a resume — the two
// bodies differ by more than `source`, so each has its own capture.
func (s *shim) sessionStartPayload(source string) ([]byte, error) {
	golden := GoldenHookSessionStartStartup
	if source == hookSourceResume {
		golden = GoldenHookSessionStartResume
	}
	return s.hookPayload(golden, map[string]any{"source": source})
}

// userPromptSubmitPayload renders the UserPromptSubmit hook's stdin for one typed line.
func (s *shim) userPromptSubmitPayload(prompt, promptID string) ([]byte, error) {
	return s.hookPayload(GoldenHookUserPromptSubmit, map[string]any{"prompt": prompt, "prompt_id": promptID})
}

// stopPayload renders the Stop hook's stdin for the answer that ends one turn, under the prompt id
// its UserPromptSubmit run carried.
func (s *shim) stopPayload(answer, promptID string) ([]byte, error) {
	return s.hookPayload(GoldenHookStop, map[string]any{"last_assistant_message": answer, "prompt_id": promptID})
}

// hookSource is the SessionStart source this invocation reports: a session started from `--resume`
// resumes, any other starts up.
func (s *shim) hookSource() string {
	if s.inv.sessionID != "" {
		return hookSourceResume
	}
	return hookSourceStartup
}

// runHooks runs every hook registered for one event, in scope order, with payload on each one's
// stdin, and records each run in the log. report — nil unless the caller wants the runs bracketed,
// as headless mode brackets SessionStart in its stream-json pair — is called twice per hook: before
// it runs with nil, after it with its outcome. source is the SessionStart shape's alone.
func (s *shim) runHooks(event, source string, payload []byte, report func(run *hookRun) error) error {
	for _, command := range hookCommands(s.hookSettingsPaths(), event, s.opts.Stderr) {
		if report != nil {
			if err := report(nil); err != nil {
				return err
			}
		}
		run := s.runHook(command, payload)
		status := run.status
		s.log.write(logLine{
			Event:        "hook",
			HookEvent:    event,
			HookSource:   source,
			HookCommand:  command,
			HookStatus:   &status,
			HookResponse: run.stdout,
		})
		if report != nil {
			if err := report(&run); err != nil {
				return err
			}
		}
	}
	return nil
}

// runSessionStartHooks runs the SessionStart hooks with the payload of this invocation's source.
func (s *shim) runSessionStartHooks(report func(run *hookRun) error) error {
	source := s.hookSource()
	payload, err := s.sessionStartPayload(source)
	if err != nil {
		return err
	}
	return s.runHooks(hookEventSessionStart, source, payload, report)
}

// hookTemplate returns a fresh copy of one captured hook event — the `hook_started` /
// `hook_response` pair the real binary emits around a SessionStart hook, which the captured
// headless streams open with.
func hookTemplate(subtype string) (map[string]any, error) {
	records, err := goldenRecords(GoldenHeadlessSuccess)
	if err != nil {
		return nil, err
	}
	for _, record := range records {
		if recordString(record, "subtype") == subtype {
			return record, nil
		}
	}
	return nil, fmt.Errorf("golden %s carries no %s event", GoldenHeadlessSuccess, subtype)
}

// hookStreamEvent renders one half of the pair headless mode emits around a hook: `hook_started`
// before it runs, `hook_response` after, both under the same hook id. run is nil for the first half.
func (s *shim) hookStreamEvent(hookID, source string, run *hookRun) (map[string]any, error) {
	subtype := "hook_started"
	if run != nil {
		subtype = "hook_response"
	}
	event, err := hookTemplate(subtype)
	if err != nil {
		return nil, err
	}
	event["session_id"] = s.sessionID
	event["uuid"] = newUUID()
	event["hook_id"] = hookID
	event["hook_event"] = hookEventSessionStart
	event["hook_name"] = hookEventSessionStart + ":" + source
	if run != nil {
		event["exit_code"] = run.status
		event["stdout"] = run.stdout
		event["stderr"] = run.stderr
		event["output"] = run.stdout
		event["outcome"] = "success"
		if run.status != 0 {
			event["outcome"] = "error"
		}
	}
	return event, nil
}

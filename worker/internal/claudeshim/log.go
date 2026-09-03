package claudeshim

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strings"
	"time"
)

// logEnvVar names the file the introspection log appends to. Unset means no log at all — the gate
// turns it on per profile, and a shim run outside the gate writes nothing.
const logEnvVar = "CLAUDE_SHIM_LOG"

// envIDVar is the environment id every dev container carries, recorded on every line so one log
// file collecting several environments' runs splits per environment.
const envIDVar = "KUBECODER_ENVIRONMENT_ID"

// loggedEnvNames is the environment subset the `start` event records: the session name the worker
// exports into the tmux session environment around a launch, the environment id the controller puts
// in the pod spec and every process there inherits, the home the shim writes into, the log's own
// variable, and the two nesting markers whose presence makes the real binary refuse a nested launch.
// A name absent from the environment is absent from the record.
var loggedEnvNames = []string{
	"HOME",
	"KUBECODER_SESSION_NAME",
	envIDVar,
	logEnvVar,
	"CLAUDECODE",
	"CLAUDE_CODE_CHILD_SESSION",
}

// logTimeLayout is RFC3339 with milliseconds, always Z — the stamp Claude Code writes in its own
// transcripts, so both files sort together.
const logTimeLayout = "2006-01-02T15:04:05.000Z07:00"

// logLine is one JSONL record. The first seven fields are the set requirement 5 fixes and are on
// every line; the rest are the per-event payload.
type logLine struct {
	Ts        string `json:"ts"`
	Pid       int    `json:"pid"`
	Mode      string `json:"mode"`
	EnvID     string `json:"env_id"`
	SessionID string `json:"session_id"`
	Cwd       string `json:"cwd"`
	Event     string `json:"event"`

	Argv []string          `json:"argv,omitempty"`
	Env  map[string]string `json:"env,omitempty"`

	HookEvent    string `json:"hook_event,omitempty"`
	HookSource   string `json:"hook_source,omitempty"`
	HookCommand  string `json:"hook_command,omitempty"`
	HookStatus   *int   `json:"hook_status,omitempty"`
	HookResponse string `json:"hook_response,omitempty"`

	Text string `json:"text,omitempty"`

	StreamType    string `json:"stream_type,omitempty"`
	StreamSubtype string `json:"stream_subtype,omitempty"`

	Status *int `json:"status,omitempty"`
}

// shimLog is the introspection log. A nil file (CLAUDE_SHIM_LOG unset) makes every write a no-op.
// The file is opened once in append mode and each line goes out in a SINGLE write, so two shim
// processes sharing one log interleave whole lines rather than tearing them.
type shimLog struct {
	file   *os.File
	stderr io.Writer

	pid       int
	cwd       string
	envID     string
	mode      string
	sessionID string
}

// openLog opens the log CLAUDE_SHIM_LOG names, or returns a no-op log when it is unset.
func openLog(opts Options) (*shimLog, error) {
	log := &shimLog{
		stderr: opts.Stderr,
		pid:    opts.Pid,
		cwd:    opts.Cwd,
		envID:  envValue(opts.Env, envIDVar),
	}
	path := envValue(opts.Env, logEnvVar)
	if path == "" {
		return log, nil
	}
	file, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return nil, fmt.Errorf("cannot open %s at %s: %w", logEnvVar, path, err)
	}
	log.file = file
	return log, nil
}

// write appends one line. A write failure is reported on stderr and the run continues: the log is
// an observation channel, and losing a line must not change what the shim does.
func (l *shimLog) write(line logLine) {
	if l.file == nil {
		return
	}
	line.Ts = time.Now().UTC().Format(logTimeLayout)
	line.Pid = l.pid
	line.Mode = l.mode
	line.EnvID = l.envID
	line.SessionID = l.sessionID
	line.Cwd = l.cwd

	body, err := json.Marshal(line)
	if err != nil {
		fmt.Fprintf(l.stderr, "claude: cannot marshal a %s log line: %v\n", line.Event, err)
		return
	}
	if _, err := l.file.Write(append(body, '\n')); err != nil {
		fmt.Fprintf(l.stderr, "claude: cannot write the %s log line: %v\n", line.Event, err)
	}
}

// start records the invocation: the full argv and the environment subset loggedEnvNames names.
func (l *shimLog) start(argv, env []string) {
	recorded := map[string]string{}
	for _, name := range loggedEnvNames {
		if value, ok := lookupEnv(env, name); ok {
			recorded[name] = value
		}
	}
	l.write(logLine{Event: "start", Argv: argv, Env: recorded})
}

// exit records the status the process ends with.
func (l *shimLog) exit(status int) {
	l.write(logLine{Event: "exit", Status: &status})
}

func (l *shimLog) close() {
	if l.file == nil {
		return
	}
	if err := l.file.Close(); err != nil {
		fmt.Fprintf(l.stderr, "claude: cannot close the log: %v\n", err)
	}
}

// lookupEnv returns the value of name in a NAME=VALUE environment and whether it is set at all.
func lookupEnv(env []string, name string) (string, bool) {
	prefix := name + "="
	for _, entry := range env {
		if strings.HasPrefix(entry, prefix) {
			return strings.TrimPrefix(entry, prefix), true
		}
	}
	return "", false
}

// envValue returns the value of name, or "" when it is unset.
func envValue(env []string, name string) string {
	value, _ := lookupEnv(env, name)
	return value
}

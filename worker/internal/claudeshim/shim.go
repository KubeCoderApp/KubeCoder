// Package claudeshim is the `claude` stand-in the worker's own test suite — and the k3s CI gate's
// environments — run in place of the real binary: the two modes the worker drives, over the same
// seam the real binary offers, plus an introspection log a check can read.
//
// Everything it emits is templated from goldens captured from the real binary (goldens/, produced
// by goldens/capture.sh), so what it writes is what the worker's own readers parse. It imports
// nothing from the worker's own packages: the agreement between what it writes and what the worker
// reads is asserted by tests inside the reader packages, never by a shared type.
package claudeshim

import (
	"errors"
	"fmt"
	"io"
)

// DefaultManagedSettingsPath is Claude Code's Linux managed-settings file — the scope the worker
// registers its hooks in (worker/internal/setup/claude.go). Callers pass it explicitly; a test
// points it at a file it wrote, because no test can write the real one.
const DefaultManagedSettingsPath = "/etc/claude-code/managed-settings.json"

// Options is one run's injected world. The library reads nothing from the process it runs in, so a
// whole run — argv, streams, environment, cwd, pid — is a value and the suite needs no built binary.
type Options struct {
	// Args is the full argv, argv[0] included.
	Args []string

	Stdin  io.Reader
	Stdout io.Writer
	Stderr io.Writer

	// Env is the environment as NAME=VALUE entries. $HOME decides where the shim writes its
	// transcript — never the user database, because every test that runs it points HOME at a
	// temporary directory.
	Env []string

	// Cwd is the launch directory: the transcript path encodes it and `system/init` reports it.
	Cwd string

	// Pid is the process id the introspection log stamps on every line.
	Pid int

	// ManagedSettingsPath is the settings file hook discovery reads before $HOME/.claude/settings.json.
	ManagedSettingsPath string

	// Interrupt ends an interactive run when it is closed, as SIGHUP, SIGTERM and SIGINT do for the
	// binary (cmd/claude-shim). A nil channel never fires, which is what a headless run and an in-process
	// test that only closes stdin want.
	Interrupt <-chan struct{}
}

// shim is one invocation: the parsed argv, the injected world, the resolved home and session id,
// and the log every event goes to.
type shim struct {
	opts      Options
	inv       invocation
	home      string
	sessionID string
	log       *shimLog
}

// Run runs one invocation to completion and returns the process exit status, with argv choosing the
// mode: `--print` is headless, its absence the interactive launch line. This is what the binary
// calls (cmd/claude-shim).
func Run(opts Options) int {
	return run(opts, "")
}

// RunHeadless runs one headless invocation: it opens the introspection log, records `start`, parses
// argv, runs the SessionStart hooks and then answers every user envelope on stdin until EOF.
//
// An argv outside the headless table — including the interactive launch line, which carries no
// `--print` — exits 2 with the reason on stderr and a `start` and an `exit` line in the log.
func RunHeadless(opts Options) int {
	return run(opts, modeHeadless)
}

// RunInteractive runs one interactive invocation: the status file and the session's first
// transcript records, the SessionStart hooks, then a turn per line on stdin until EOF or Interrupt.
// An argv carrying `--print` is rejected here as the interactive launch line is by RunHeadless.
func RunInteractive(opts Options) int {
	return run(opts, modeInteractive)
}

// run is the bracket both modes share: the log opened around everything, the `start` line carrying
// the argv that failed to parse as much as one that did, and the `exit` line carrying the status
// the process ends on. want restricts which mode the argv may select; "" accepts either.
func run(opts Options, want mode) int {
	log, err := openLog(opts)
	if err != nil {
		fmt.Fprintf(opts.Stderr, "claude: %v\n", err)
		return 1
	}
	defer log.close()

	status := dispatch(opts, log, want)
	log.exit(status)
	return status
}

func dispatch(opts Options, log *shimLog, want mode) int {
	inv, argvErr := parseArgv(opts.Args)
	if argvErr == nil && want != "" && inv.mode != want {
		argvErr = fmt.Errorf("--print selects headless mode: this argv is the %s line, not the %s one", inv.mode, want)
	}

	var s *shim
	var setupErr error
	if argvErr == nil {
		s, setupErr = newShim(opts, inv, log)
	}

	log.start(opts.Args, opts.Env)

	switch {
	case argvErr != nil:
		fmt.Fprintf(opts.Stderr, "claude: %v\n", argvErr)
		return 2
	case setupErr != nil:
		fmt.Fprintf(opts.Stderr, "claude: %v\n", setupErr)
		return 1
	case s.inv.mode == modeHeadless:
		return s.headless()
	}
	return s.interactive()
}

// newShim resolves what both modes need: the home to write into and the session id — the one
// `--resume` names, or a fresh one — and stamps both onto the log.
func newShim(opts Options, inv invocation, log *shimLog) (*shim, error) {
	home := envValue(opts.Env, "HOME")
	if home == "" {
		return nil, errors.New("HOME is not set")
	}
	sessionID := inv.sessionID
	if sessionID == "" {
		sessionID = newUUID()
	}
	log.mode = string(inv.mode)
	log.sessionID = sessionID
	return &shim{opts: opts, inv: inv, home: home, sessionID: sessionID, log: log}, nil
}

// emit writes one stream-json event to stdout as a single line and records it in the log.
func (s *shim) emit(event map[string]any) error {
	line, err := marshalRecord(event)
	if err != nil {
		return err
	}
	if _, err := s.opts.Stdout.Write(append(line, '\n')); err != nil {
		return err
	}
	s.log.write(logLine{
		Event:         "stdout",
		StreamType:    recordString(event, "type"),
		StreamSubtype: recordString(event, "subtype"),
	})
	return nil
}

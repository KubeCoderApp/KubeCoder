package claudeshim

import (
	"errors"
	"fmt"
	"strings"
)

// mode is the run mode argv selects. `--print` is what decides it: the worker's headless engine
// passes it (buildArgv), its interactive launcher does not (BuildClaudeCommand).
type mode string

const (
	modeHeadless    mode = "headless"
	modeInteractive mode = "interactive"
)

// invocation is one parsed argv: the mode, the session id `--resume` carries (empty for a fresh
// session) and the interactive launch line's optional positional prompt — the resume nudge on a
// resume, a fresh create's first instruction otherwise.
type invocation struct {
	mode      mode
	sessionID string
	prompt    string
}

// argvFlag is one accepted flag: whether it takes a following value, and which table holds it.
type argvFlag struct {
	value       bool
	interactive bool
	headless    bool
}

// argvTable is the whole flag vocabulary the shim accepts — the two tables the worker emits and
// nothing else: the interactive launch line (worker/internal/setup/claude.go, BuildClaudeCommand)
// and the headless list (worker/internal/headless/process.go, buildArgv). Every value but
// `--resume`'s is accepted and ignored. Rejecting everything outside this table is what turns a
// worker-side argv change that forgets the shim red instead of passing silently.
var argvTable = map[string]argvFlag{
	"--print":                        {headless: true},
	"--verbose":                      {headless: true},
	"--dangerously-skip-permissions": {interactive: true, headless: true},
	"--input-format":                 {value: true, headless: true},
	"--output-format":                {value: true, headless: true},
	"--include-partial-messages":     {headless: true},
	"--resume":                       {value: true, interactive: true, headless: true},
	"--agent":                        {value: true, headless: true},
	"--model":                        {value: true, headless: true},
	"--effort":                       {value: true, headless: true},
	"--disable-slash-commands":       {headless: true},
	"--strict-mcp-config":            {headless: true},
	"--settings":                     {value: true, headless: true},
	"--mcp-config":                   {value: true, interactive: true, headless: true},
}

// parseArgv parses one argv (argv[0] included) against argvTable. An unknown flag, a value flag
// with nothing following it, a flag from the other table, or a positional the interactive launch
// line does not carry is an error — the caller exits 2 with it on stderr.
func parseArgv(argv []string) (invocation, error) {
	if len(argv) == 0 {
		return invocation{}, errors.New("empty argv")
	}

	var inv invocation
	var seen []string
	var positionals []string
	args := argv[1:]
	for i := 0; i < len(args); i++ {
		arg := args[i]
		if !strings.HasPrefix(arg, "-") {
			positionals = append(positionals, arg)
			continue
		}
		flag, ok := argvTable[arg]
		if !ok {
			return invocation{}, fmt.Errorf("unrecognised flag %s", arg)
		}
		seen = append(seen, arg)
		if flag.value {
			if i+1 >= len(args) {
				return invocation{}, fmt.Errorf("flag %s needs a value", arg)
			}
			i++
			if arg == "--resume" {
				inv.sessionID = args[i]
			}
		}
	}

	inv.mode = modeInteractive
	for _, arg := range seen {
		if arg == "--print" {
			inv.mode = modeHeadless
		}
	}
	for _, arg := range seen {
		flag := argvTable[arg]
		if (inv.mode == modeHeadless && !flag.headless) || (inv.mode == modeInteractive && !flag.interactive) {
			return invocation{}, fmt.Errorf("flag %s is not in the %s table", arg, inv.mode)
		}
	}

	switch {
	case inv.mode == modeHeadless && len(positionals) > 0:
		return invocation{}, fmt.Errorf("headless mode takes no positional argument, got %q", positionals[0])
	case len(positionals) > 1:
		return invocation{}, fmt.Errorf("at most one positional prompt, got %d", len(positionals))
	case len(positionals) == 1:
		inv.prompt = positionals[0]
	}
	return inv, nil
}

// Interactive reports whether an argv selects interactive mode — the launch line, which carries no
// `--print`. The binary asks before it installs its signal handler: only an interactive run has an
// Interrupt to close and a status file to remove, while a headless run MUST keep SIGTERM's default
// disposition, because the engine's Kill sends SIGTERM and waits killGrace before it escalates to
// SIGKILL (worker/internal/headless/process.go).
func Interactive(argv []string) bool {
	inv, err := parseArgv(argv)
	return err == nil && inv.mode == modeInteractive
}

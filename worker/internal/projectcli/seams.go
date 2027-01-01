package projectcli

import (
	"io"
	"os"
	"path/filepath"
	"time"

	"github.com/charmbracelet/colorprofile"
	"golang.org/x/term"

	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
)

// DefaultProjectYAML is the manifest path resolved RELATIVE to the process working directory — the
// repo root when `kc project` runs in-pod (cwd = the repo). There is no upward tree-walk: the slice
// pins one file per repo at a known location for discoverability.
const DefaultProjectYAML = ".kubecoder/project.yaml"

// ProjectYAMLEnvOverride lets a caller point the reader at another file (dev/test convenience),
// mirroring cexec's KUBECODER_TOOL_ACTIVATION_JSON / config's KUBECODER_ENV_JSON overrides.
const ProjectYAMLEnvOverride = "KUBECODER_PROJECT_YAML"

// NewDeps wires the production seams: the on-disk byte source, the real subprocess runner, the
// process working directory as the repo root, os.Stdout/os.Stderr, the real terminal width the
// status markers are right-aligned at, whether os.Stdout renders colour, and the run log (its
// directory, the default tail, and the clock and pid that name the file). This is the only file
// that touches the real filesystem, terminal, or environment — the reader and runner logic are pure
// over the Deps seams.
func NewDeps() Deps {
	return Deps{
		Source: readProjectYAML,
		Runner: wexec.OSRunner{},
		Pwd:    getwd(),
		Out:    os.Stdout,
		Err:    os.Stderr,
		Width:  stdoutWidth(),
		Color:  stdoutColor(),
		LogDir: DefaultLogDir,
		Tail:   DefaultTail,
		Now:    time.Now,
		Pid:    os.Getpid(),
	}
}

// stdoutWidth resolves the width Deps.Width carries for the CLI path. It is a var so a test can
// assert the CLI constructor takes its width from the real terminal WITHOUT needing one (mirroring
// the cli-layer function seams); production always resolves the real os.Stdout terminal.
var stdoutWidth = func() int { return terminalWidth(os.Stdout) }

// terminalWidth returns f's width in columns, or 0 — the "no usable width" fallback signal — when f
// is not a terminal (a pipe, a redirect, a capture buffer) or its size cannot be read. `kc project`
// is a short-lived foreground run, so the width is read ONCE at construction: there is no resize
// handling. Pure over its argument so it is unit-testable against a non-terminal file without
// swapping the os.Stdout global (the sessioncli fileIsTerminal precedent); term.GetSize is the same
// call cexec's currentSize uses.
func terminalWidth(f *os.File) int {
	w, _, err := term.GetSize(int(f.Fd()))
	if err != nil {
		return 0
	}
	return w
}

// stdoutColor resolves whether Deps.Color is set on the CLI path. It is a var for the same reason
// stdoutWidth is: a test asserts the CLI constructor consults the real os.Stdout without needing a
// terminal.
var stdoutColor = func() bool { return colorEnabled(os.Stdout, os.Environ()) }

// colorEnabled reports whether w renders colour, delegating the WHOLE decision to
// colorprofile.Detect — NO_COLOR, CLICOLOR/CLICOLOR_FORCE, TERM (including `dumb`), terminfo and
// isatty in one call, with no hand-rolled detection here. Profiles at or below ASCII carry no
// colour; ANSI and above do. Pure over its arguments (the terminalWidth precedent), so a test drives
// every rule against a non-terminal file and a literal environment.
func colorEnabled(w io.Writer, env []string) bool {
	return colorprofile.Detect(w, env) > colorprofile.ASCII
}

// NewDepsForRepo wires the production seams for a SPECIFIC repo root rather than the process cwd:
// the on-disk byte source at <repoRoot>/.kubecoder/project.yaml, the real subprocess runner, the
// repo root as Pwd, and the caller-supplied Out/Err sinks (the env-wide project endpoints capture
// into buffers). It is the multi-repo fan-out constructor slice 076 uses — each repo dir gets its
// own Deps with cwd = that repo root, so the daemon never relies on its own process cwd. The
// KUBECODER_PROJECT_YAML override is deliberately NOT consulted here (the fan-out addresses each
// repo by absolute path); a missing/unreadable file collapses to ok=false, the "not set up" signal
// the fan-out skips — same as readProjectYAML.
//
// It deliberately leaves Deps.Width and Deps.Color at their zero values: the fan-out's transcript is
// captured into a buffer and returned as the surface-③ POST /projects/{verb} body, a WIRE payload —
// so it renders the fixed-gap no-TTY layout, uncoloured, ALWAYS, by construction, and can never
// become dependent on whatever terminal (if any) the daemon happens to have been started with. It
// leaves Deps.LogDir and Deps.Tail at zero for the same reason: the transcript stays the status lines
// and failure dumps, with no tail and no footer naming a file its fleet callers cannot open.
func NewDepsForRepo(repoRoot string, out, errW io.Writer) Deps {
	path := filepath.Join(repoRoot, DefaultProjectYAML)
	return Deps{
		Source: func() ([]byte, bool) {
			b, err := os.ReadFile(path)
			if err != nil {
				return nil, false
			}
			return b, true
		},
		Runner: wexec.OSRunner{},
		Pwd:    repoRoot,
		Out:    out,
		Err:    errW,
	}
}

// readProjectYAML reads the manifest (ProjectYAMLEnvOverride, else DefaultProjectYAML relative to
// cwd) and returns (bytes,true) on a successful read or (nil,false) on ANY read error — an absent
// or unreadable file is the "not set up" signal the caller distinguishes from a malformed one (a
// present file that parses is the only path that reaches parse). Mirrors cexec's Activation seam.
func readProjectYAML() ([]byte, bool) {
	path := os.Getenv(ProjectYAMLEnvOverride)
	if path == "" {
		path = DefaultProjectYAML
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, false
	}
	return b, true
}

// getwd returns the working directory (the repo root for cwd resolution), or empty if it cannot be
// read — in which case ResolveCwd joins against "" and cwds resolve relative to the process cwd.
func getwd() string {
	wd, err := os.Getwd()
	if err != nil {
		return ""
	}
	return wd
}

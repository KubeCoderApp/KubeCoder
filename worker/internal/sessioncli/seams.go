package sessioncli

import (
	"os"
	"os/exec"
	"strings"
	"syscall"

	tea "github.com/charmbracelet/bubbletea"
	"golang.org/x/term"

	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// NewDeps wires the production seams: the real localhost client, the Bubble Tea program runner
// over os.Stdin/os.Stdout, the stdout/stderr writers, the tmux-attach exec (replacing the process
// image), and the TTY detector. The transport (auto/attach/no-attach) is threaded from the cobra
// --attach/--no-attach flags. The decision logic in cli.go + the model in model.go are what tests
// cover; these seams are exercised live (LV-01) — real tmux attach + a real terminal cannot be
// sandbox-verified.
func NewDeps(transport Transport) Deps {
	// Observe the process working directory once (the directory the VS Code task was invoked in).
	// An error leaves Pwd "" so the modes fail loudly (cli.go guards an empty pwd) rather than
	// silently mis-scoping the picker or starting in env.cwd.
	pwd, _ := os.Getwd()
	return Deps{
		Pwd:       pwd,
		Client:    localclient.New(),
		Transport: transport,
		RunPicker: func(m tea.Model) (tea.Model, error) {
			// Inline rendering (no alt-screen): the picker is a list and the `code tunnel` task
			// terminal may be a degraded PTY. Bubble Tea owns raw mode + restores the terminal on
			// quit BEFORE Attach execs (which replaces the process image on success).
			return tea.NewProgram(m, tea.WithInput(os.Stdin), tea.WithOutput(os.Stdout)).Run()
		},
		Out:              os.Stdout,
		Err:              os.Stderr,
		Attach:           attachTmux,
		IsTTY:            isTTY,
		AttachedSessions: queryAttachedSessions,
	}
}

// NewDepsWithCwd wires the production seams like NewDeps and additionally threads the `--cwd <path>`
// override (slice 050, WK-05): cwdSet is cobra's Flags().Changed("cwd") and cwd the flag value. When
// cwdSet is true the create funnel forces cwd and skips the launch-folder picker; the create-path
// commands (bare `session` / `session create`) use this constructor, while `reconnect` keeps the
// plain NewDeps (it carries no --cwd).
func NewDepsWithCwd(transport Transport, cwd string, cwdSet bool) Deps {
	d := NewDeps(transport)
	d.LaunchCwd = cwd
	d.LaunchCwdSet = cwdSet
	return d
}

// isTTY reports whether stdin is a REAL terminal (WK-03), the same term.IsTerminal check already
// used at internal/cexec/seams.go:83. The prior os.ModeCharDevice idiom mis-classified /dev/null as
// interactive (it IS a character device but not a terminal), silently dead-ending a piped
// `kc session create </dev/null`; term.IsTerminal correctly reports false for it while a real
// terminal / a genuine pipe or regular-file redirect keep their existing classification.
func isTTY() bool {
	return term.IsTerminal(int(os.Stdin.Fd()))
}

// attachArgv builds the EXACT-match `tmux attach` argv for a session name. tmux PREFIX-matches a
// bare `-t <name>` target, so session.TmuxTarget's `=name` form is used to attach exactly the
// named session and never a name that extends it (#39, the third WK-01 targeting site). It reuses
// the same exact-match builder as the has-session/kill sites so the form has one source of truth.
// Pure so it is unit-testable without syscall.Exec.
func attachArgv(name string) []string {
	return []string{"tmux", "attach", "-t", session.TmuxTarget(name)}
}

// attachTmux replaces the current process image with `tmux attach -t =<name>` so the operator's
// terminal becomes the tmux client directly (syscall.Exec; it does not return on success).
func attachTmux(name string) error {
	bin, err := exec.LookPath("tmux")
	if err != nil {
		return err
	}
	return syscall.Exec(bin, attachArgv(name), os.Environ())
}

// attachedListArgv builds the argv for the attached-session query (WK-01, hotfixed post-slice-067
// per the WK-01 tmux-query hotfix brief): tmux prints one "<session-name>" line per attached CLIENT
// (not per session), via `#{client_session}`. A session with two clients simply appears twice; a
// session with no client never appears. This form was chosen over the original
// `list-sessions -F "#{session_name}\t#{session_attached}"` because real tmux 3.5a does not preserve
// a literal tab in `-F` output (it renders as `_`), which made the tab-based parse a permanent
// no-op in production. Pure so it is unit-testable without exec.
func attachedListArgv() []string {
	return []string{"tmux", "list-clients", "-F", "#{client_session}"}
}

// parseAttachedSessions parses attachedListArgv's output into a name->attached set: every non-blank
// line IS an attached session name (one line per attached client), so it is added to the set with
// value true. Duplicate lines from multiple clients on the same session simply coalesce into one map
// entry. Blank lines (including the trailing newline's empty tail) are skipped. Unlike the prior
// tab-separated `list-sessions` form, there is no separator or count field to parse — and therefore
// no way for a rendering quirk to defeat the parse.
func parseAttachedSessions(output string) map[string]bool {
	attached := make(map[string]bool)
	for _, line := range strings.Split(output, "\n") {
		if line == "" {
			continue
		}
		attached[line] = true
	}
	return attached
}

// queryAttachedSessions is the production AttachedSessions seam (WK-01, LV-01): it runs
// attachedListArgv() and parses its output. A non-nil error (tmux absent from PATH, no tmux server
// running, etc.) is returned verbatim so the caller (filterAttached) fails OPEN — it never turns a
// query failure into an empty/shrunk picker.
func queryAttachedSessions() (map[string]bool, error) {
	argv := attachedListArgv()
	out, err := exec.Command(argv[0], argv[1:]...).Output()
	if err != nil {
		return nil, err
	}
	return parseAttachedSessions(string(out)), nil
}

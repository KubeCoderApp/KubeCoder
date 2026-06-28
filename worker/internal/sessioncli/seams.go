package sessioncli

import (
	"os"
	"os/exec"
	"syscall"

	tea "github.com/charmbracelet/bubbletea"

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
		Out:    os.Stdout,
		Err:    os.Stderr,
		Attach: attachTmux,
		IsTTY:  isTTY,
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

// isTTY reports whether stdin is a real terminal, the stdlib idiom: a character device has the
// os.ModeCharDevice bit set.
func isTTY() bool {
	info, err := os.Stdin.Stat()
	if err != nil {
		return false
	}
	return info.Mode()&os.ModeCharDevice != 0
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

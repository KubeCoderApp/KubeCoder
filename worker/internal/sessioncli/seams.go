package sessioncli

import (
	"os"
	"os/exec"
	"os/signal"
	"strings"
	"syscall"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"golang.org/x/term"

	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// windowIdEnvVar is the environment variable the VS Code extension injects into the terminals a
// given window creates, carrying that window's own opaque id (KUBECODER_ prefix per D106 — it is a
// KubeCoder-owned variable, so no upstream-name exemption applies). `kc` reads it once per
// invocation and sends it on whichever emitting route the invocation takes, so the open-session
// signal names the window that asked. Unset is the normal case, not an error.
const windowIdEnvVar = "KUBECODER_VSCODE_WINDOW_ID"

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
		Pwd: pwd,
		// Observe the originating VS Code window ONCE, here, on the Pwd precedent — a value read from
		// the process inside the production constructor, so every mode gets it without a second read
		// and every test drives it through the Deps field instead of the real environment. An unset
		// variable yields "" (no originating window), which is the ordinary plain-shell case.
		VSCodeWindowId: os.Getenv(windowIdEnvVar),
		Client:         localclient.New(),
		Transport:      transport,
		RunPicker: func(m tea.Model) (tea.Model, error) {
			// The interactive views are an alternate-screen TUI application (D163): the program
			// takes the whole screen for its lifetime and leaves the operator's scrollback
			// untouched. Bubble Tea enters the alternate screen BEFORE the first frame is written
			// and restores the main screen buffer plus raw mode on quit, so nothing is left behind
			// and Attach execs on a clean tty (it replaces the process image on success).
			//
			// Alt-screen entry is a program option here, so it is exercised live (LV-01) rather
			// than in the sandbox: a RunPicker fake sees only a tea.Model and learns nothing about
			// the program's options.
			return tea.NewProgram(m, tea.WithAltScreen(), tea.WithInput(os.Stdin), tea.WithOutput(os.Stdout)).Run()
		},
		Out:           os.Stdout,
		Err:           os.Stderr,
		Attach:        attachTmux,
		IsTTY:         isTTY,
		AttachedNames: attachedTmuxSessions,
	}
}

// NewConnectDeps wires the production seams like NewDeps and additionally threads the two flags only
// `kc session` itself carries: the `--cwd <path>` override (slice 050, WK-05 — cwdSet is cobra's
// Flags().Changed("cwd") and cwd the flag value, so `--cwd ""` stays distinguishable from an absent
// flag) and `--omit-current-folder` (R2). When cwdSet is true every create in the invocation launches
// in cwd and the picker's New tab aims at that folder. `session attach` carries neither flag and no
// Deps at all (AttachDeps).
func NewConnectDeps(transport Transport, cwd string, cwdSet, omitCurrentFolder bool) Deps {
	d := NewDeps(transport)
	d.LaunchCwd = cwd
	d.LaunchCwdSet = cwdSet
	d.OmitCurrentFolder = omitCurrentFolder
	return d
}

// NewListDeps wires the production seams for `kc session list` (slice 087): the real localhost
// client, stdio, and time.Now for the relative last-activity render. It carries NOTHING else — list
// is a read-only render verb, so unlike NewDeps it wires no TTY detector, no tmux attach, and no
// picker runner; there is nothing for it to open.
func NewListDeps() ListDeps {
	return ListDeps{
		Client: localclient.New(),
		Out:    os.Stdout,
		Err:    os.Stderr,
		Now:    time.Now,
	}
}

// NewDriveDeps wires the production seams for the headless-drive subcommands (create-headless /
// interrupt / status / end): the real localhost client, stdio, the real filesystem prompt/response
// I/O, the stdin-TTY detector, and time.Now/time.Sleep. It carries NO signal channel — only `send`
// installs one (NewSendDeps), so a Ctrl+C on the other subcommands is not swallowed.
func NewDriveDeps() DriveDeps {
	return DriveDeps{
		Client:     localclient.New(),
		Out:        os.Stdout,
		Err:        os.Stderr,
		In:         os.Stdin,
		ReadFile:   os.ReadFile,
		WriteFile:  os.WriteFile,
		StdinIsTTY: func() bool { return fileIsTerminal(os.Stdin) },
		Now:        time.Now,
		Sleep:      time.Sleep,
	}
}

// NewSendDeps wires NewDriveDeps plus the SIGINT/SIGTERM signal channel `send` watches: on a kill it
// POSTs an interrupt before exiting 130 so a killed synchronous send never strands a busy turn.
func NewSendDeps() DriveDeps {
	d := NewDriveDeps()
	ch := make(chan os.Signal, 1)
	signal.Notify(ch, syscall.SIGINT, syscall.SIGTERM)
	d.Signals = ch
	return d
}

// isTTY reports whether stdin is a real terminal (WK-03). It uses term.IsTerminal rather than the
// os.ModeCharDevice idiom: a character device that is not a terminal (e.g. /dev/null) must report
// non-interactive, so `kc session </dev/null` creates in the caller's cwd instead of picking, and
// `kc session --ui </dev/null` errors out. Mirrors cexec's detectTerm stdin check (cexec/seams.go).
func isTTY() bool {
	return fileIsTerminal(os.Stdin)
}

// fileIsTerminal reports whether f is a real terminal. Pure over its argument so the classification
// is unit-testable (an opened /dev/null / a regular file) without swapping the os.Stdin global.
func fileIsTerminal(f *os.File) bool {
	return term.IsTerminal(int(f.Fd()))
}

// attachedTmuxSessions returns the set of tmux session names that currently have a client attached
// (WK-01), so the reconnect picker can hide a session already open in another terminal. It runs
// `tmux list-clients -F '#{client_session}'` (one attached session name per client row) and parses
// the output. On ANY error (no tmux, no server, no clients) it degrades to an EMPTY set — the goal
// is to HIDE already-attached sessions, so on doubt show them all rather than hide one the operator
// needs. Exercised live in the pod (LV-01); tests fake the Deps.AttachedNames seam and unit-test
// the pure parseAttachedClients helper.
func attachedTmuxSessions() map[string]bool {
	out, err := exec.Command("tmux", "list-clients", "-F", "#{client_session}").Output()
	if err != nil {
		return map[string]bool{}
	}
	return parseAttachedClients(string(out))
}

// parseAttachedClients parses `tmux list-clients -F '#{client_session}'` output into the set of
// attached session names: one name per line, blank/trailing lines skipped, the same name on multiple
// client rows deduped into the set. Always returns a non-nil map (empty output -> empty set). Pure so
// it is unit-testable without exec.Command.
func parseAttachedClients(out string) map[string]bool {
	names := map[string]bool{}
	for _, line := range strings.Split(out, "\n") {
		if name := strings.TrimSpace(line); name != "" {
			names[name] = true
		}
	}
	return names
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

package sessioncli

import (
	"os"
	"os/exec"
	"os/signal"
	"syscall"
	"time"

	tea "charm.land/bubbletea/v2"
	"golang.org/x/term"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// windowIdEnvVar is the environment variable the VS Code extension injects into the terminals a
// given window creates, carrying that window's own opaque id (KUBECODER_ prefix per D106 — it is a
// KubeCoder-owned variable, so no upstream-name exemption applies). `kc` reads it once per
// invocation and sends it on whichever emitting route the invocation takes, so the open-session
// signal names the window that asked. Unset is the normal case, not an error.
const windowIdEnvVar = "KUBECODER_VSCODE_WINDOW_ID"

// launchIdEnvVar is the environment variable the VS Code extension injects into the ONE panel a
// press of Start Claude Session opens, carrying an id it minted for that panel (KUBECODER_ prefix
// per D106, like the window id). Its presence is what turns the `--attach` emit back on: `kc` sends
// the id with the open-session signal so the extension recognises the session as belonging to a
// panel it already opened. Unset is the normal case — an operator's own `kc session --attach`
// carries none and emits nothing, exactly as before.
const launchIdEnvVar = "KUBECODER_VSCODE_LAUNCH_ID"

// reconnectEmitTimeout bounds the reconnect arm's advisory open-session emit (openExisting under
// --attach, cli.go). The daemon is same-pod and that emit is worth only the session name the panel
// learns from it, so one that accepts the connection and then never answers must cost the tmux attach
// this much and no more: the shared client's 10 s would be a visible stall on a path that made no
// daemon call at all before the emit was added. Shell completion's own 300 ms is the precedent for
// what a fail-fast loopback caller picks.
const reconnectEmitTimeout = 300 * time.Millisecond

// newEmitClient builds that bounded client. It takes the base URL — completion.go's loopbackSessions
// precedent — so a test drives the production bound against a hung httptest server, with no daemon.
func newEmitClient(baseURL string) localclient.Client {
	return localclient.NewShortDeadline(baseURL, reconnectEmitTimeout)
}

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
		// The launch id is observed on the same terms as the window id beside it: once, here, so the
		// modes read it off Deps and never the process environment.
		VSCodeLaunchId: os.Getenv(launchIdEnvVar),
		Client:         localclient.New(),
		EmitClient:     newEmitClient(localclient.BaseURL),
		Transport:      transport,
		RunPicker: func(m tea.Model) (tea.Model, error) {
			// The seam wires the terminal and nothing else: the alternate screen D163 asks for is a
			// property of what the model renders (tabApp.View sets it), so the program carries no
			// option that a RunPicker fake could miss. Bubble Tea enters the alternate screen before
			// the first frame is written and restores the main screen buffer plus raw mode on quit,
			// so nothing is left behind and Attach execs on a clean tty (it replaces the process
			// image on success).
			return tea.NewProgram(m, tea.WithInput(os.Stdin), tea.WithOutput(os.Stdout)).Run()
		},
		Out:    os.Stdout,
		Err:    os.Stderr,
		Attach: attachTmux,
		IsTTY:  isTTY,
		// The attached-session query has ONE home, session.AttachedTmuxSessions (the daemon reaches
		// the same var through the launcher's TmuxAttached seam). It is a rebindable package var, so
		// this reads its value at NewDeps call time — production calls NewDeps once per invocation.
		AttachedNames: session.AttachedTmuxSessions,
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
// client, stdio, time.Now for the relative last-activity render, and the real terminal width the
// trailing Title column is cut at (#818). It carries NOTHING else — list is a read-only render verb,
// so unlike NewDeps it wires no tmux attach and no picker runner; there is nothing for it to open.
func NewListDeps() ListDeps {
	return ListDeps{
		Client: localclient.New(),
		Out:    os.Stdout,
		Err:    os.Stderr,
		Now:    time.Now,
		Width:  stdoutWidth(),
	}
}

// stdoutWidth resolves the width NewListDeps carries. It is a var so a test can assert the
// constructor takes its width from the real terminal WITHOUT needing one (the projectcli
// stdoutWidth precedent); production always resolves the real os.Stdout terminal.
var stdoutWidth = func() int { return terminalWidth(os.Stdout) }

// terminalWidth returns f's width in columns, or 0 — the "no usable width" signal that leaves the
// title verbatim — when f is not a terminal (a pipe, a redirect, a capture buffer) or its size
// cannot be read. `kc session list` is a one-shot render, so the width is read ONCE at construction:
// there is no resize handling. Pure over its argument so it is unit-testable against a non-terminal
// file without swapping the os.Stdout global, exactly like fileIsTerminal below; term.GetSize is the
// same call projectcli's terminalWidth and cexec's currentSize use.
func terminalWidth(f *os.File) int {
	w, _, err := term.GetSize(int(f.Fd()))
	if err != nil {
		return 0
	}
	return w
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

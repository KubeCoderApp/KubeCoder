// Package sessioncli is the testable decision logic for the two worker-binary modes the VS
// Code tasks invoke (split 2): "Reconnect Claude" (the unified interactive TTY picker) and
// "Start a new session" (a direct start-and-attach). Both are HTTP clients of the worker's
// localhost sub-path (localclient) that then exec `tmux attach` — they are short-lived
// foreground CLI processes, never part of the worker server's lifecycle, and add no
// worker->controller surface (BND-01/D002).
//
// The interactive picker is built on Bubble Tea + Lipgloss (D072): Bubble Tea owns raw mode, key
// decoding, in-place repaint, resize, and terminal cleanup. Every external effect is an
// injectable seam (Deps): the localhost client, the tea.Program runner, the stdout/stderr
// writers, the tmux-attach exec, and a TTY detector — so the picker ordering/keymap/empty-list/
// Esc/no-TTY logic and the direct mode are fully covered with fakes (no real terminal, no real
// tmux, no network). The model is preferentially driven via Update/View directly in tests.
package sessioncli

import (
	"fmt"
	"io"
	"sort"
	"time"

	tea "github.com/charmbracelet/bubbletea"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
)

// startNewLabel + exitLabel are the two synthetic picker rows (not real sessions).
const (
	startNewLabel = "Start new session"
	exitLabel     = "Exit"
)

// Deps are the injectable seams the modes depend on. Production wires real seams (NewDeps);
// tests inject fakes.
type Deps struct {
	// Pwd is the process working directory the mode was invoked in (os.Getwd in NewDeps), used
	// VERBATIM both as the picker's cwd filter and as the cwd a new session starts in. Empty when
	// os.Getwd failed; both modes treat an empty Pwd as a fatal precondition (D082).
	Pwd string
	// Client is the localhost sub-path client.
	Client localclient.Client
	// RunPicker runs the Bubble Tea program to completion and returns the final model (so the
	// caller reads model.chosen/model.quit). Production wires tea.NewProgram(...).Run(); tests
	// drive the model headlessly (Update/View) and rarely call this.
	RunPicker func(m tea.Model) (tea.Model, error)
	// Out / Err are the picker UI / error sinks (the modes are a CLI, not the worker server —
	// they print to stdout/stderr, never slog).
	Out io.Writer
	Err io.Writer
	// Attach execs `tmux attach -t =<name>` (replacing the process image in production; tests
	// record the requested name instead).
	Attach func(name string) error
	// IsTTY reports whether a real terminal is attached. The picker prints-and-exits-non-zero
	// when there is no TTY (and never constructs the tea.Program without a terminal).
	IsTTY func() bool
}

// entry is one selectable picker row: a session (action=actionAttach, target=name) or a
// synthetic row (Start new session / Exit). For a session the title/cwd/lastActivityAt feed the
// two-line render; a synthetic row carries only its label and renders a single bold line.
type entry struct {
	label          string // synthetic-row label / session name (the View title for synthetics)
	summary        string // best-effort /resume-style summary (View title when non-empty)
	cwd            string
	lastActivityAt time.Time
	isSynthetic    bool
	action         action
	target         string // the tmux session name to attach (for actionAttach)
}

// title is the entry's display title: the summary when present, else the label (session name /
// synthetic label).
func (e entry) title() string {
	if e.summary != "" {
		return e.summary
	}
	return e.label
}

type action int

const (
	actionAttach   action = iota // attach to entry.target
	actionStartnew               // POST start then attach the returned name
	actionExit                   // close doing nothing
)

// StartSession is the direct "Start a new session" mode: POST start in the process pwd on the
// localhost sub-path, read back the assigned name, exec tmux attach to it. Returns a process exit
// code. It fails loudly on an empty pwd (os.Getwd failed) — it is NOT protected by Reconnect's
// guard, and a cwd-less start would silently default to env.cwd (V-TUI).
func StartSession(d Deps) int {
	if d.Pwd == "" {
		fmt.Fprintln(d.Err, "cannot determine working directory")
		return 1
	}
	op, err := d.Client.Start(d.Pwd)
	if err != nil {
		fmt.Fprintln(d.Err, "failed to start session:", err)
		return 1
	}
	if err := d.Attach(op.Name); err != nil {
		fmt.Fprintln(d.Err, "failed to attach:", err)
		return 1
	}
	return 0
}

// Reconnect is the unified interactive picker, scoped to the process pwd. Returns a process exit
// code. It fails loudly on an empty pwd (os.Getwd failed) — an empty pwd would match no recorded
// (absolute) session and would start a new session in the wrong place (V-TUI).
func Reconnect(d Deps) int {
	if d.Pwd == "" {
		fmt.Fprintln(d.Err, "cannot determine working directory")
		return 1
	}

	resp, err := d.Client.List()
	if err != nil {
		fmt.Fprintln(d.Err, "failed to list sessions:", err)
		return 1
	}

	entries := buildEntries(resp, d.Pwd)

	// No TTY: print the list (name + hint) without attaching and exit non-zero so the caller can
	// tmux attach by name itself. Bubble Tea is NEVER constructed without a terminal.
	if !d.IsTTY() {
		for _, e := range entries {
			if hint := noTTYHint(e); hint != "" {
				fmt.Fprintf(d.Out, "%s\t%s\n", e.label, hint)
			} else {
				fmt.Fprintln(d.Out, e.label)
			}
		}
		return 1
	}

	final, err := d.RunPicker(newPickerModel(entries))
	if err != nil {
		fmt.Fprintln(d.Err, "picker error:", err)
		return 1
	}
	pm := final.(pickerModel)
	if pm.quit || pm.chosen == nil {
		return 0 // Esc / ctrl+c (or no choice) — exit without attaching
	}
	return activate(d, *pm.chosen)
}

// noTTYHint builds the one-line hint printed beside a session in the no-TTY fallback: its cwd
// (rendered relative-under-/work, WK-12) + a relative last-activity (and the summary when
// present). Synthetic rows have no hint.
func noTTYHint(e entry) string {
	if e.isSynthetic {
		return ""
	}
	return fmt.Sprintf("%s  %s", displayCwd(e.cwd), humanize(e.lastActivityAt, time.Now()))
}

// buildEntries builds the selectable list scoped to pwd: the tracked sessions whose recorded Cwd
// EQUALS pwd (a verbatim absolute-string compare, no normalisation — the client-side cwd filter,
// WK-07/RE-01), re-sorted most-recently-active first so the picker order never depends on the
// caller, then "Start new session" ALWAYS last. With NO surviving sessions the list is exactly
// ["Exit", "Start new session"] (Exit first so a reflexive Enter closes doing nothing).
func buildEntries(resp contracts.SessionListResponse, pwd string) []entry {
	views := make([]contracts.SessionView, 0, len(resp.Sessions))
	for _, v := range resp.Sessions {
		if v.Cwd == pwd {
			views = append(views, v)
		}
	}
	sort.SliceStable(views, func(i, j int) bool {
		return views[i].LastActivityAt.After(views[j].LastActivityAt)
	})

	if len(views) == 0 {
		return []entry{
			{label: exitLabel, isSynthetic: true, action: actionExit},
			{label: startNewLabel, isSynthetic: true, action: actionStartnew},
		}
	}

	entries := make([]entry, 0, len(views)+1)
	for _, v := range views {
		summary := ""
		if v.Summary != nil {
			summary = *v.Summary
		}
		entries = append(entries, entry{
			label:          v.Name,
			summary:        summary,
			cwd:            v.Cwd,
			lastActivityAt: v.LastActivityAt,
			action:         actionAttach,
			target:         v.Name,
		})
	}
	entries = append(entries, entry{label: startNewLabel, isSynthetic: true, action: actionStartnew})
	return entries
}

// activate performs the selected entry's action and returns the process exit code.
func activate(d Deps, e entry) int {
	switch e.action {
	case actionExit:
		return 0 // close doing nothing
	case actionStartnew:
		op, err := d.Client.Start(d.Pwd)
		if err != nil {
			fmt.Fprintln(d.Err, "failed to start session:", err)
			return 1
		}
		if err := d.Attach(op.Name); err != nil {
			fmt.Fprintln(d.Err, "failed to attach:", err)
			return 1
		}
		return 0
	default: // actionAttach
		if err := d.Attach(e.target); err != nil {
			fmt.Fprintln(d.Err, "failed to attach:", err)
			return 1
		}
		return 0
	}
}

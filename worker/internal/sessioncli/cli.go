// Package sessioncli is the testable decision logic for the two worker-binary modes the VS
// Code tasks invoke (split 2): "Reconnect Claude" (the unified interactive TTY picker) and
// "Start a new session" (a direct start-and-attach). Both are HTTP clients of the worker's
// localhost sub-path (localclient) that then exec `tmux attach` — they are short-lived
// foreground CLI processes, never part of the worker server's lifecycle, and add no
// worker->controller surface (BND-01/D002).
//
// Every external effect is an injectable seam (Deps): the localhost client, a key-reader, the
// stdout/stderr writers, the tmux-attach exec, and a stdlib-only TTY detector — so the picker
// ordering/keymap/empty-list/Esc/no-TTY logic and the direct mode are fully covered with fakes
// (no real terminal, no real tmux, no network).
package sessioncli

import (
	"fmt"
	"io"
	"sort"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
)

// Key is a parsed terminal key the picker reacts to (the production reader maps ANSI escape
// sequences onto these; tests script them directly).
type Key int

const (
	KeyOther Key = iota
	KeyUp
	KeyDown
	KeyEnter
	KeyEsc
)

// startNewLabel + exitLabel are the two synthetic picker rows (not real sessions).
const (
	startNewLabel = "Start new session"
	exitLabel     = "Exit"
)

// Deps are the injectable seams the modes depend on. Production wires real seams (NewDeps);
// tests inject fakes.
type Deps struct {
	// Client is the localhost sub-path client.
	Client localclient.Client
	// ReadKey reads the next key from the terminal (the picker's only stdin input). Production
	// uses a stdlib ANSI-escape parser over os.Stdin in raw mode; tests script a key stream.
	ReadKey func() (Key, error)
	// Out / Err are the picker UI / error sinks (the modes are a CLI, not the worker server —
	// they print to stdout/stderr, never slog).
	Out io.Writer
	Err io.Writer
	// Attach execs `tmux attach -t <name>` (replacing the process image in production; tests
	// record the requested name instead).
	Attach func(name string) error
	// IsTTY reports whether a real terminal is attached (stdlib-only: os.Stdin Stat +
	// os.ModeCharDevice). The picker prints-and-exits-non-zero when there is no TTY.
	IsTTY func() bool
}

// entry is one selectable picker row: a session (action=actionAttach, target=name) or a
// synthetic row (Start new session / Exit). hint is the rendered /resume-style line.
type entry struct {
	label  string
	hint   string
	action action
	target string // the tmux session name to attach (for actionAttach)
}

type action int

const (
	actionAttach   action = iota // attach to entry.target
	actionStartnew               // POST start then attach the returned name
	actionExit                   // close doing nothing
)

// StartSession is the direct "Start a new session" mode: POST start on the localhost sub-path,
// read back the assigned name, exec tmux attach to it. Returns a process exit code.
func StartSession(d Deps) int {
	op, err := d.Client.Start()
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

// Reconnect is the unified interactive picker. Returns a process exit code.
func Reconnect(d Deps) int {
	resp, err := d.Client.List()
	if err != nil {
		fmt.Fprintln(d.Err, "failed to list sessions:", err)
		return 1
	}

	entries := buildEntries(resp)

	// No TTY: print the list (name + hint) without attaching and exit non-zero so the caller can
	// tmux attach by name itself.
	if !d.IsTTY() {
		for _, e := range entries {
			if e.hint != "" {
				fmt.Fprintf(d.Out, "%s\t%s\n", e.label, e.hint)
			} else {
				fmt.Fprintln(d.Out, e.label)
			}
		}
		return 1
	}

	return runPicker(d, entries)
}

// buildEntries builds the selectable list: the tracked sessions (already most-recently-active
// first from ListLocal, but re-sorted defensively so the picker order never depends on the
// caller) each rendered as name + hint, then "Start new session" ALWAYS last. With NO tracked
// sessions the list is exactly ["Exit", "Start new session"] (Exit first so a reflexive Enter
// closes doing nothing).
func buildEntries(resp contracts.SessionListResponse) []entry {
	views := make([]contracts.SessionView, len(resp.Sessions))
	copy(views, resp.Sessions)
	sort.SliceStable(views, func(i, j int) bool {
		return views[i].LastActivityAt.After(views[j].LastActivityAt)
	})

	if len(views) == 0 {
		return []entry{
			{label: exitLabel, action: actionExit},
			{label: startNewLabel, action: actionStartnew},
		}
	}

	entries := make([]entry, 0, len(views)+1)
	for _, v := range views {
		entries = append(entries, entry{
			label:  v.Name,
			hint:   renderHint(v),
			action: actionAttach,
			target: v.Name,
		})
	}
	entries = append(entries, entry{label: startNewLabel, action: actionStartnew})
	return entries
}

// renderHint builds the /resume-style hint line for a session view: last-activity + cwd, plus
// the summary when present.
func renderHint(v contracts.SessionView) string {
	hint := fmt.Sprintf("%s  %s  %s", v.State, v.Cwd, v.LastActivityAt.Format("2006-01-02 15:04"))
	if v.Summary != nil && *v.Summary != "" {
		hint += "  " + *v.Summary
	}
	return hint
}

// runPicker runs the interactive loop over a TTY: arrow keys move the selection (re-rendering),
// Enter activates the selected entry, Esc exits without attaching. The FIRST entry is
// pre-selected.
func runPicker(d Deps, entries []entry) int {
	selected := 0
	render(d.Out, entries, selected)
	for {
		key, err := d.ReadKey()
		if err != nil {
			fmt.Fprintln(d.Err, "input error:", err)
			return 1
		}
		switch key {
		case KeyUp:
			if selected > 0 {
				selected--
			}
			render(d.Out, entries, selected)
		case KeyDown:
			if selected < len(entries)-1 {
				selected++
			}
			render(d.Out, entries, selected)
		case KeyEsc:
			return 0 // exit without attaching
		case KeyEnter:
			return activate(d, entries[selected])
		}
	}
}

// activate performs the selected entry's action and returns the process exit code.
func activate(d Deps, e entry) int {
	switch e.action {
	case actionExit:
		return 0 // close doing nothing
	case actionStartnew:
		op, err := d.Client.Start()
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

// render draws the selectable list with the current selection marked. The picker UI is a plain
// terminal list (no curses); each draw reprints the full list so a re-render reflects the move.
func render(out io.Writer, entries []entry, selected int) {
	for i, e := range entries {
		marker := "  "
		if i == selected {
			marker = "> "
		}
		if e.hint != "" {
			fmt.Fprintf(out, "%s%s\t%s\n", marker, e.label, e.hint)
		} else {
			fmt.Fprintf(out, "%s%s\n", marker, e.label)
		}
	}
}

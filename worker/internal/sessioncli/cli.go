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

// Transport is where a selected session opens (WK-16): Auto signals the extension and falls back to
// an in-place attach when no extension is listening; Attach forces an in-place attach AND suppresses
// the open-session emit (no double-open); NoAttach emits but never falls back to an in-place attach.
// The cobra --attach/--no-attach flags resolve to these (the zero value is TransportAuto).
type Transport int

const (
	TransportAuto     Transport = iota // default: signal if deliverable, else in-place attach
	TransportAttach                    // --attach: in-place attach, suppress the emit, no confirmation
	TransportNoAttach                  // --no-attach: emit, never attach in place
)

// Deps are the injectable seams the modes depend on. Production wires real seams (NewDeps);
// tests inject fakes.
type Deps struct {
	// Pwd is the process working directory the mode was invoked in (os.Getwd in NewDeps), used
	// VERBATIM both as the picker's cwd filter and as the cwd a new session starts in. Empty when
	// os.Getwd failed; the modes treat an empty Pwd as a fatal precondition (D082).
	Pwd string
	// Client is the localhost sub-path client.
	Client localclient.Client
	// Transport is where a selected session opens (auto/attach/no-attach), resolved from the cobra
	// --attach/--no-attach flags. The zero value is TransportAuto (the default behaviour).
	Transport Transport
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
	// AttachedSessions queries the local tmux server for the set of session names that currently
	// have >=1 client attached (name -> true; absent/false = not attached), WK-01/#98. It is
	// UNRELATED to the test-only recordAttach helper (which records what THIS process attaches
	// to) — this seam queries what OTHER terminals already have attached. Queried once per
	// reconnectPicker call. A non-nil error means "unknown"; filterAttached then fails OPEN
	// (treats it as an empty set / filters nothing) rather than shrinking or emptying the picker.
	AttachedSessions func() (map[string]bool, error)
	// LaunchCwd / LaunchCwdSet carry the `--cwd <path>` override (slice 050, WK-05). When
	// LaunchCwdSet is true the create funnel forces LaunchCwd as the launch cwd VERBATIM (no CLI
	// validation) and skips the launch-folder picker for EVERY create in the invocation; presence is
	// detected via cobra's Flags().Changed("cwd"), so `--cwd ""` forces "" (→ env.cwd default). Both
	// default to the zero value = "no override; resolve the launch cwd via the folder picker".
	LaunchCwd    string
	LaunchCwdSet bool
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

// SmartSession is the bare `kc session` smart default (WK-13): it counts the RUNNING sessions
// in the calling cwd and routes — 0 -> create a fresh session; exactly 1 -> open that one (no
// one-item picker); >=2 -> the reconnect picker. A lone STOPPED in-cwd session counts as 0 (never
// auto-open a dead session, Q1). It fails loudly on an empty pwd (a new entrypoint must carry the
// same precondition as StartSession/Reconnect, so it never mis-scopes the count). The chosen branch
// applies d.Transport.
func SmartSession(d Deps) int {
	if d.Pwd == "" {
		fmt.Fprintln(d.Err, "cannot determine working directory")
		return 1
	}

	resp, err := d.Client.List()
	if err != nil {
		fmt.Fprintln(d.Err, "failed to list sessions:", err)
		return 1
	}

	running := runningInCwd(resp, d.Pwd)
	switch len(running) {
	case 0:
		return createSession(d)
	case 1:
		return openExisting(d, running[0].Name)
	default:
		return reconnectPicker(d, resp)
	}
}

// StartSession is the `session create` mode: always create a fresh session in the process pwd and
// apply the transport (signal-not-attach by default). Returns a process exit code. It fails loudly
// on an empty pwd (os.Getwd failed) — a cwd-less start would silently default to env.cwd (V-TUI).
func StartSession(d Deps) int {
	if d.Pwd == "" {
		fmt.Fprintln(d.Err, "cannot determine working directory")
		return 1
	}
	return createSession(d)
}

// Reconnect is the `session reconnect` mode: always show the interactive picker, scoped to the
// process pwd. Returns a process exit code. It fails loudly on an empty pwd (os.Getwd failed) — an
// empty pwd would match no recorded (absolute) session and would start a new session in the wrong
// place (V-TUI).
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
	return reconnectPicker(d, resp)
}

// runningInCwd returns the RUNNING sessions recorded in pwd (a verbatim absolute-string compare on
// cwd + a state==running filter). It drives the smart-default 0/1/>=2 decision ONLY — the picker's
// buildEntries lists ALL states (D082); only the automatic decision keys on running (Q1/WK-13).
func runningInCwd(resp contracts.SessionListResponse, pwd string) []contracts.SessionView {
	var out []contracts.SessionView
	for _, v := range resp.Sessions {
		if v.Cwd == pwd && v.State == contracts.SessionStateRunning {
			out = append(out, v)
		}
	}
	return out
}

// reconnectPicker runs the cwd-scoped picker over an already-fetched list and routes the chosen
// entry through the transport. Ctrl+A in the picker toggles to the all-folders view (WK-14). With no
// TTY it keeps today's print-list-exit-1 fallback (the ≥2/picker branch, Q5).
//
// filterAttached runs FIRST, before anything else — hiding already-attached sessions (WK-01/#98) —
// so the filtered resp is the single shared basis for every path that materializes a list below: the
// default cwd-scoped view AND the no-TTY print list (both built from entries/buildEntries(resp, ...)
// here), and the Ctrl+A all-folders rebuild (via newPickerModel(resp, ...)'s stored .resp field,
// which pickerModel.Update reads for buildAllFolderEntries — see model.go). If filtering empties
// resp.Sessions, entriesFromViews already returns the existing no-candidates [Exit, Start new
// session] pair, so the picker never dead-ends.
func reconnectPicker(d Deps, resp contracts.SessionListResponse) int {
	resp = filterAttached(d, resp)
	entries := buildEntries(resp, d.Pwd)

	// No TTY: print the cwd-scoped list (name + hint) without attaching and exit non-zero so the
	// caller can tmux attach by name itself. Bubble Tea is NEVER constructed without a terminal.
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

	final, err := d.RunPicker(newPickerModel(resp, d.Pwd))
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

// filterAttached hides every session with a currently-attached tmux client from resp (WK-01/#98):
// reconnecting to an already-attached session is not useful. It calls d.AttachedSessions() ONCE; on
// an error, or a nil/empty result, it returns resp UNCHANGED (fail open — showing every session IS
// the correct behavior when attachment could not be determined, never a shrunk or emptied picker).
// Otherwise it returns a NEW SessionListResponse whose Sessions is resp.Sessions with every session
// whose name is attached removed, preserving order.
func filterAttached(d Deps, resp contracts.SessionListResponse) contracts.SessionListResponse {
	attached, err := d.AttachedSessions()
	if err != nil || len(attached) == 0 {
		return resp
	}
	kept := make([]contracts.SessionView, 0, len(resp.Sessions))
	for _, v := range resp.Sessions {
		if !attached[v.Name] {
			kept = append(kept, v)
		}
	}
	resp.Sessions = kept
	return resp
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

// buildEntries builds the cwd-scoped selectable list: the tracked sessions whose recorded Cwd EQUALS
// pwd (a verbatim absolute-string compare, no normalisation — the client-side cwd filter, WK-07/
// RE-01, listing ALL states per D082), re-sorted most-recently-active first so the picker order never
// depends on the caller, then "Start new session" ALWAYS last. With NO surviving sessions the list
// is exactly ["Exit", "Start new session"] (Exit first so a reflexive Enter closes doing nothing).
func buildEntries(resp contracts.SessionListResponse, pwd string) []entry {
	views := make([]contracts.SessionView, 0, len(resp.Sessions))
	for _, v := range resp.Sessions {
		if v.Cwd == pwd {
			views = append(views, v)
		}
	}
	return entriesFromViews(views)
}

// buildAllFolderEntries builds the all-folders selectable list (the Ctrl+A toggle, WK-14): the
// tracked sessions across EVERY folder, restricted to RUNNING sessions (a cross-folder reconnect
// only makes sense for a live session), most-recently-active first, then "Start new session" last.
func buildAllFolderEntries(resp contracts.SessionListResponse) []entry {
	views := make([]contracts.SessionView, 0, len(resp.Sessions))
	for _, v := range resp.Sessions {
		if v.State == contracts.SessionStateRunning {
			views = append(views, v)
		}
	}
	return entriesFromViews(views)
}

// entriesFromViews sorts the views most-recently-active first and renders them as picker rows, then
// appends the synthetic Start-new row (or the empty-list ["Exit","Start new"] pair). Shared by the
// cwd-scoped and all-folders builders so both produce an identically-shaped list.
func entriesFromViews(views []contracts.SessionView) []entry {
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

// activate performs the selected entry's action and returns the process exit code, routing through
// the transport: Start-new -> createSession; a session row -> openExisting (so a cross-folder pick
// opens in the session's own cwd via the registry, WK-14).
func activate(d Deps, e entry) int {
	switch e.action {
	case actionExit:
		return 0 // close doing nothing
	case actionStartnew:
		return createSession(d)
	default: // actionAttach
		return openExisting(d, e.target)
	}
}

// resolveLaunchCwd resolves the cwd a new session launches in, fronting the create funnel with the
// launch-folder picker (slice 050, D104). It returns the resolved cwd to send to Client.Start and a
// cancelled flag (Esc/Ctrl+C -> the create is aborted with no Start). The order:
//   - --cwd given (Q1): force LaunchCwd verbatim and skip the picker for THIS create;
//   - fetch error (Q4): create in pwd with a VISIBLE stderr warning (never hard-fail a create);
//   - no candidates (WK-06): create in pwd directly (no dead-end picker);
//   - no TTY (Q2): skip the picker and create in pwd (a non-interactive create still works);
//   - otherwise: run the folder picker; the chosen row's launchCwd is the create cwd (WK-02); a
//     clean Esc/Ctrl+C cancels the create, but a RunPicker construction/runtime error (WK-04/#103)
//     degrades to a pwd-create instead — see below.
func resolveLaunchCwd(d Deps) (cwd string, cancelled bool) {
	if d.LaunchCwdSet {
		return d.LaunchCwd, false
	}

	cands, err := d.Client.Cwds()
	if err != nil {
		fmt.Fprintln(d.Err, "warning: could not fetch launch-folder candidates:", err)
		return d.Pwd, false
	}
	if len(cands) == 0 {
		return d.Pwd, false
	}
	if !d.IsTTY() {
		return d.Pwd, false
	}

	entries, cursor := buildFolderEntries(cands, d.Pwd)
	final, err := d.RunPicker(newFolderModel(entries, cursor))
	if err != nil {
		// WK-04/#103: a RunPicker construction/runtime failure (the cancelreader/epoll class) is
		// NOT a genuine cancel — degrade to a pwd-create (like the fetch-error/no-candidates/no-TTY
		// fallbacks above) instead of silently swallowing it and starting nothing. This branch is
		// textually distinct from reconnectPicker's OWN d.RunPicker error branch (cli.go above),
		// which is untouched and stays exit 1 with "picker error:" — the two are deliberately NOT
		// unified (REQ-13).
		fmt.Fprintln(d.Err, "warning: launch-folder picker failed, creating in the current folder:", err)
		return d.Pwd, false
	}
	fm := final.(folderModel)
	if fm.quit || fm.chosen == nil {
		return "", true // Esc / ctrl+c (or no choice) -> cancel the create
	}
	return fm.chosen.launchCwd, false
}

// createSession creates a fresh session and applies the transport (WK-08/10/16). It first resolves
// the launch cwd through resolveLaunchCwd (the launch-folder picker / --cwd override, slice 050):
//   - a cancel (Esc/Ctrl+C) returns 0 with NO Start (no session started);
//   - --attach: create WITHOUT emitting (no double-open) and attach in place, no confirmation;
//   - auto/--no-attach: create emitting; if deliverable -> confirm + exit; else auto falls back to
//     an in-place attach, no-attach prints the distinct honest line and exits.
func createSession(d Deps) int {
	cwd, cancelled := resolveLaunchCwd(d)
	if cancelled {
		return 0 // the operator cancelled the folder picker — exit 0, start nothing
	}
	if d.Transport == TransportAttach {
		op, _, err := d.Client.Start(cwd, true) // suppress emit (no double-open)
		if err != nil {
			fmt.Fprintln(d.Err, "failed to start session:", err)
			return 1
		}
		return attachInPlace(d, op.Name)
	}
	op, deliverable, err := d.Client.Start(cwd, false)
	if err != nil {
		fmt.Fprintln(d.Err, "failed to start session:", err)
		return 1
	}
	return finishSignalPath(d, op.Name, deliverable)
}

// openExisting opens an EXISTING session by name and applies the transport (WK-09/10/16):
//   - --attach: skip the signal entirely and attach in place (no emit, no confirmation);
//   - auto/--no-attach: hit the open-existing route; if deliverable -> confirm + exit; else auto
//     falls back to an in-place attach (cwd-agnostic via tmux), no-attach prints the honest line.
func openExisting(d Deps, name string) int {
	if d.Transport == TransportAttach {
		return attachInPlace(d, name)
	}
	deliverable, err := d.Client.OpenExisting(name)
	if err != nil {
		fmt.Fprintln(d.Err, "failed to open session:", err)
		return 1
	}
	return finishSignalPath(d, name, deliverable)
}

// finishSignalPath is the shared transport tail for the emitting create / open-existing paths:
//   - deliverable -> print the VS Code confirmation and exit 0 (no in-place attach), WK-08/09/15;
//   - not deliverable + auto -> fall back to an in-place tmux attach, no message, WK-10;
//   - not deliverable + no-attach -> print the distinct honest line and exit 0 (never the
//     "Opening…" line, never silent), Q2/WK-16.
func finishSignalPath(d Deps, name string, deliverable bool) int {
	if deliverable {
		fmt.Fprintf(d.Out, "Opening session %q in VS Code…\n", name)
		return 0
	}
	if d.Transport == TransportNoAttach {
		fmt.Fprintf(d.Out, "Started session %q, but no VS Code window is listening. Re-run `kc session` to open it.\n", name)
		return 0
	}
	return attachInPlace(d, name)
}

// attachInPlace execs `tmux attach` for the named session in the calling terminal (the no-subscriber
// fallback / --attach path). It prints no confirmation — the session is right there.
func attachInPlace(d Deps, name string) int {
	if err := d.Attach(name); err != nil {
		fmt.Fprintln(d.Err, "failed to attach:", err)
		return 1
	}
	return 0
}

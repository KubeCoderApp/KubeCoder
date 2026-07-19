// Package sessioncli is the testable decision logic behind the `kc session` connect verbs: the
// bare-`kc session` smart default, `session create`, `session reconnect` (the interactive TTY
// views), and the non-interactive `session attach <name>` (attach.go). They are HTTP clients of the
// worker's localhost sub-path (localclient) that then exec `tmux attach` — short-lived foreground
// CLI processes, never part of the worker server's lifecycle, and they add no worker->controller
// surface (BND-01/D002).
//
// The interactive views are ONE alternate-screen Bubble Tea + Lipgloss program (D072, amended by
// D163; sessionApp in app.go): Bubble Tea owns raw mode, key decoding, in-place repaint, resize,
// and terminal cleanup, and the single program routes between the session view and the
// launch-folder view rather than running one program per view. Every external effect is an
// injectable seam (Deps): the localhost client, the tea.Program runner, the stdout/stderr writers,
// the tmux-attach exec, and a TTY detector — so the ordering/keymap/empty-list/Esc/no-TTY logic and
// the direct create mode are fully covered with fakes (no real terminal, no real tmux, no network).
// The program decides but never acts: it returns an outcome, and the caller performs every effect
// that outcome implies once the terminal is restored (applyOutcome) — it starts, opens and attaches
// nothing itself, and writes nothing to the terminal. Its one call of its own is the read-only
// launch-folder candidate fetch on the view transition (sessionApp, app.go). The model is
// preferentially driven via Update/View directly in tests.
//
// The connect-surface rework's two-tab picker (tabApp, tabapp.go) is STAGED in this package
// alongside sessionApp and has no caller yet. It is the program that ships; the change that points
// the connect verbs at it deletes sessionApp and the funnel that runs it in one step, because no
// partial rewiring can report honestly what a shipped command does. Until then sessionApp is this
// package's only live interactive surface, and tabApp's tests are its only consumer.
package sessioncli

import (
	"fmt"
	"io"
	"path/filepath"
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
	// caller reads the sessionApp's outcome). Production wires an alternate-screen
	// tea.NewProgram(..., tea.WithAltScreen()).Run() (seams.go); tests drive the model headlessly
	// (Update/View).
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
	// AttachedNames returns the set of tmux session names that currently have a client attached
	// (WK-01). Every entrypoint that could OPEN a session reads it ONCE per invocation and threads it
	// down: the reconnect picker hides an already-attached session from every view (cwd-scoped,
	// Ctrl+A all-folders, no-TTY print list), and the smart default excludes it from the
	// running-in-cwd routing (#139) — reconnecting to, or auto-opening, a session already open in
	// another terminal is not useful. `kc session attach <name>` is the deliberate escape hatch for a
	// second client and carries no such seam at all (AttachDeps, attach.go). Production queries the
	// local tmux server; a query error degrades to an empty set (show all). A nil map hides nothing.
	AttachedNames func() map[string]bool
	// LaunchCwd / LaunchCwdSet carry the `--cwd <path>` override (slice 050, WK-05). When
	// LaunchCwdSet is true the create funnel forces the launch cwd and skips the launch-folder picker
	// for EVERY create in the invocation; presence is detected via cobra's Flags().Changed("cwd"), so
	// `--cwd ""` forces "" (→ env.cwd default). LaunchCwd holds the flag value AS GIVEN — every
	// consumer reads it through resolvedLaunchCwd, which makes a relative value absolute against Pwd.
	// Both default to the zero value = "no override; resolve the launch cwd via the folder picker".
	LaunchCwd    string
	LaunchCwdSet bool
}

// resolvedLaunchCwd turns the `--cwd <path>` flag value into the launch cwd that leaves the CLI: a
// RELATIVE value is made absolute against the CALLER's process working directory (Pwd), so
// `kc session --cwd sub` run in /work/Repo launches in /work/Repo/sub rather than /work/sub (#244).
//
// Resolving here is what keeps two different relative-path semantics from colliding at one rule: the
// worker's single normaliser (config.ResolveLaunchCwd, D091) joins a relative cwd onto /work, which is
// RIGHT for the folder picker's candidates (they are /work-relative by design, D087/D091) and WRONG
// for this flag, which the operator types against their own shell cwd. Sending an absolute path makes
// the flag immune to that join; the worker-side rule is untouched, and picker-chosen launch cwds never
// come through here.
//
// Two values pass through unchanged:
//   - an ABSOLUTE value, which is already unambiguous (and which ResolveLaunchCwd returns verbatim);
//   - the EMPTY string, which `--cwd ""` uses to force the env.cwd default. Making it absolute would
//     silently rewrite it to the caller's pwd and break that contract, so the empty case is explicit.
//
// It is a PURE transform over (flag value, pwd): it touches no filesystem and validates no existence —
// a missing directory still degrades via the worker's launch-time fallback (D091), not a CLI error.
// Every entrypoint that reaches it has already failed loudly on an empty Pwd (D082), so it never
// resolves against nothing.
func (d Deps) resolvedLaunchCwd() string {
	if d.LaunchCwd == "" || filepath.IsAbs(d.LaunchCwd) {
		return d.LaunchCwd
	}
	return filepath.Join(d.Pwd, d.LaunchCwd)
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

// SmartSession is the bare `kc session` smart default (WK-13): it counts the RUNNING, NOT
// already-attached sessions in the calling cwd and routes — 0 -> create a fresh session; exactly
// 1 -> open that one (no one-item picker); >=2 -> the reconnect picker. A lone STOPPED in-cwd
// session counts as 0 (never auto-open a dead session, Q1), and so does a lone RUNNING one that is
// already attached in another terminal (#139: auto-opening it would mirror it into a second tmux
// client rather than give it an independent view — both clients share ONE window, which tmux resizes
// to fit the newly-attached client under its default `window-size latest`, reflowing the terminal
// already in the session. `kc session attach <name>` is the escape hatch when a second client IS
// what the operator wants). It fails loudly on an empty
// pwd (a new entrypoint must carry the same precondition as StartSession/Reconnect, so it never
// mis-scopes the count). The attached-set is read ONCE here and threaded into both the routing
// predicate and the >=2 picker, so no invocation queries tmux twice. The chosen branch applies
// d.Transport.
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

	attached := d.AttachedNames()
	running := runningInCwd(resp, d.Pwd, attached)
	switch len(running) {
	case 0:
		return createSession(d)
	case 1:
		return openExisting(d, running[0].Name)
	default:
		return reconnectPicker(d, resp, attached)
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
	return reconnectPicker(d, resp, d.AttachedNames())
}

// runningInCwd returns the RUNNING sessions recorded in pwd that are NOT already client-attached: a
// verbatim absolute-string compare on cwd, a state==running filter, the attached-set filter, and the
// headless exclusion. `attached` is the tmux-local attached-session set; a nil map hides nothing. It
// drives the smart-default 0/1/>=2 decision ONLY — the picker's buildEntries lists ALL states
// (D082); only the automatic decision keys on running (Q1/WK-13).
//
// The attached filter mirrors the picker's (WK-01) onto the smart default with NO special case
// (#139): when EVERY running in-cwd session is attached the count is 0 and the smart default creates
// fresh. That is what the picker would have offered anyway — an all-attached picker holds only
// Exit / Start new session — so the one predicate covers the 0/1/>=2 arms alike.
func runningInCwd(resp contracts.SessionListResponse, pwd string, attached map[string]bool) []contracts.SessionView {
	var out []contracts.SessionView
	for _, v := range resp.Sessions {
		if v.Cwd == pwd && v.State == contracts.SessionStateRunning && !attached[v.Name] && !isHeadless(v) {
			out = append(out, v)
		}
	}
	return out
}

// isHeadless reports whether a unified list view is a headless (programmatic) session, which the
// connect CLI's smart default + reconnect/attach picker EXCLUDE: a headless session has no tmux to
// attach, so it is never a reconnect/open target (slice 075). It still appears on the unified wire
// list with its mode; the exclusion is a client-side filter, so no wire contract changes.
func isHeadless(v contracts.SessionView) bool {
	return v.Mode == contracts.SessionModeHeadless
}

// reconnectPicker runs the cwd-scoped picker over an already-fetched list and routes the chosen
// entry through the transport. Ctrl+A in the picker toggles to the all-folders view (WK-14). With no
// TTY it keeps today's print-list-exit-1 fallback (the ≥2/picker branch, Q5).
//
// `attached` is the CALLER's attached-set: each entrypoint reads the Deps.AttachedNames seam ONCE
// per invocation and passes it down (Reconnect at entry; SmartSession before its routing predicate),
// so the smart default's >=2 arm reaches the picker without a second tmux query.
func reconnectPicker(d Deps, resp contracts.SessionListResponse, attached map[string]bool) int {
	// The attached-set is threaded into every view (the no-TTY print list AND the program's session
	// view, whose Ctrl+A rebuild re-applies it) so a session hidden in the cwd view never reappears
	// in the all-folders view (WK-01).
	entries := buildEntries(resp, d.Pwd, attached)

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

	final, err := d.RunPicker(newSessionApp(d, resp, attached))
	if err != nil {
		// A program construction/runtime failure (NOT a clean Esc) degrades to a pwd-create with a
		// visible warning rather than dead-ending (WK-04). The write is safe here: RunPicker has
		// returned, so no alt-screen program is holding the terminal. createSession re-enters the
		// funnel; with an empty Cwds() it short-circuits to the pwd (no second program).
		fmt.Fprintln(d.Err, "warning: session picker failed, creating a new session in the current folder:", err)
		return createSession(d)
	}
	return applyOutcome(d, final.(sessionApp).outcome)
}

// applyOutcome performs the program's decision — and is the ONLY place that does. Every effect runs
// here, after the program has returned and Bubble Tea has restored the terminal: the localhost
// Start/Open calls, the tmux attach exec (which replaces the process image, so it must run on a
// clean tty outside the alternate screen), and every stderr write. A warning the program raised
// while it was running is deferred into the outcome and printed here, on the restored terminal — a
// stderr write into a live alt-screen frame would corrupt it.
//
// Only outcomeCreate carries a cwd to start in, so neither Esc outcome can reach a Start.
func applyOutcome(d Deps, o outcome) int {
	if o.warning != "" {
		fmt.Fprintln(d.Err, o.warning)
	}
	switch o.kind {
	case outcomeExit:
		return 0 // the Exit row, or Esc on the session view — close doing nothing
	case outcomeCancel:
		return 0 // Esc on the folder view — the create is abandoned, nothing is started
	case outcomeCreate:
		return startInCwd(d, o.cwd)
	default: // outcomeOpen
		// A cross-folder pick opens in the session's OWN cwd: the open-existing route carries the
		// cwd from the registry (WK-14).
		return openExisting(d, o.name)
	}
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
// RE-01, listing ALL states per D082) and that are NOT already client-attached (WK-01 — `attached`
// carries the tmux-local attached-session set; a nil map hides nothing), re-sorted most-recently-active
// first so the picker order never depends on the caller, then "Start new session" ALWAYS last. With NO
// surviving sessions the list is exactly ["Exit", "Start new session"] (Exit first so a reflexive Enter
// closes doing nothing).
func buildEntries(resp contracts.SessionListResponse, pwd string, attached map[string]bool) []entry {
	views := make([]contracts.SessionView, 0, len(resp.Sessions))
	for _, v := range resp.Sessions {
		if v.Cwd == pwd && !attached[v.Name] && !isHeadless(v) {
			views = append(views, v)
		}
	}
	return entriesFromViews(views)
}

// buildAllFolderEntries builds the all-folders selectable list (the Ctrl+A toggle, WK-14): the
// tracked sessions across EVERY folder, restricted to RUNNING sessions (a cross-folder reconnect
// only makes sense for a live session) that are NOT already client-attached (WK-01 — the SAME
// `attached` set the cwd view uses, so a hidden session never reappears here), most-recently-active
// first, then "Start new session" last.
func buildAllFolderEntries(resp contracts.SessionListResponse, attached map[string]bool) []entry {
	views := make([]contracts.SessionView, 0, len(resp.Sessions))
	for _, v := range resp.Sessions {
		if v.State == contracts.SessionStateRunning && !attached[v.Name] && !isHeadless(v) {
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

// createSession creates a fresh session on the paths that reach a create with NO session view to
// route from: the bare-`session` 0-branch, `session create`, and the degraded picker-error path. It
// IS the create funnel (slice 050, D104) — every fallback that decides a launch-folder view is not
// needed at all runs HERE, before any program, so a create that needs no view never enters the
// alternate screen and never flashes an empty one. The order:
//   - --cwd given (Q1): force the resolved LaunchCwd and skip the view for THIS create;
//   - fetch error (Q4): create in pwd with a VISIBLE stderr warning (never hard-fail a create);
//   - no candidates (WK-06): create in pwd directly (no dead-end view);
//   - no TTY (Q2): skip the view and create in pwd (a non-interactive create still works — the
//     deliberate opposite of the reconnect picker's print-and-exit-1);
//   - otherwise: run the program STARTING on the folder view; the chosen row's launchCwd is the
//     create cwd (WK-02). A clean Esc/Ctrl+C cancels the create; a program RUNTIME error degrades to
//     a pwd-create with a visible warning rather than a cancel (WK-04).
//
// The same funnel order is mirrored inside the program for the session view's "Start new session"
// row (sessionApp.startNew), which cannot leave the program to reach this one without stacking a
// second program's frame below the session list.
func createSession(d Deps) int {
	if d.LaunchCwdSet {
		return startInCwd(d, d.resolvedLaunchCwd())
	}

	cands, err := d.Client.Cwds()
	if err != nil {
		fmt.Fprintln(d.Err, "warning: could not fetch launch-folder candidates:", err)
		return startInCwd(d, d.Pwd)
	}
	if len(cands) == 0 {
		return startInCwd(d, d.Pwd)
	}
	if !d.IsTTY() {
		return startInCwd(d, d.Pwd)
	}

	entries, cursor := buildFolderEntries(cands, d.Pwd)
	final, err := d.RunPicker(newFolderApp(entries, cursor))
	if err != nil {
		fmt.Fprintln(d.Err, "warning: launch-folder picker failed, creating a new session in the current folder:", err)
		return startInCwd(d, d.Pwd)
	}
	return applyOutcome(d, final.(sessionApp).outcome)
}

// startInCwd creates a fresh session in the resolved launch cwd and applies the transport
// (WK-08/10/16):
//   - --attach: create WITHOUT emitting (no double-open) and attach in place, no confirmation;
//   - auto/--no-attach: create emitting; if deliverable -> confirm + exit; else auto falls back to
//     an in-place attach, no-attach prints the distinct honest line and exits.
func startInCwd(d Deps, cwd string) int {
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

// Package sessioncli is the testable decision logic behind the `kc session` connect verbs: the one
// smart `kc session` and its `--new` / `--ui` overrides (this file), and the non-interactive
// `session attach <name>` (attach.go). They are HTTP clients of the worker's localhost sub-path
// (localclient) that then exec `tmux attach` — short-lived foreground CLI processes, never part of
// the worker server's lifecycle, and they add no worker->controller surface (BND-01/D002).
//
// The interactive surface is ONE alternate-screen Bubble Tea + Lipgloss program (D072, amended by
// D163; tabApp in tabapp.go) holding BOTH tabs resident — New, the launch-folder rows a session is
// created in, and Reconnect, the cross-folder rows an existing session is opened from — so switching
// tabs repaints rather than routing between views or fetching anything. Every external effect is an
// injectable seam (Deps): the localhost client, the tea.Program runner, the stdout/stderr writers,
// the tmux-attach exec, and a TTY detector — so the routing/keymap/empty-list/Esc/no-TTY logic and
// the direct create mode are fully covered with fakes (no real terminal, no real tmux, no network).
// The program decides but never acts: it returns an outcome, and the caller performs every effect
// that outcome implies once the terminal is restored (applyOutcome) — it starts, opens and attaches
// nothing itself, and writes nothing to the terminal. It makes no external call of its own either:
// both tabs' rows are resolved HERE, before it is constructed. The model is preferentially driven
// via Update/View directly in tests.
package sessioncli

import (
	"fmt"
	"io"
	"path/filepath"
	"sort"
	"time"

	tea "charm.land/bubbletea/v2"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
)

// Transport is where a selected session opens (WK-16): Auto signals the extension and falls back to
// an in-place attach when no connected window would act on the signal (nothing subscribed, or
// nothing whose declared window id accepts it); Attach forces an in-place attach and suppresses the
// open-session emit unless the invocation carries a VS Code launch id, in which case it emits so the
// launching panel learns the session's name (Deps.VSCodeLaunchId); NoAttach emits but never falls
// back to an in-place attach. The cobra --attach/--no-attach flags resolve to these (the zero value
// is TransportAuto).
//
// Both attaching transports need a TERMINAL to attach in, and neither pretends otherwise: without
// one Attach refuses up front (in Connect, before any client call) and Auto prints instead of
// falling back (finishSignalPath). NoAttach never attaches, so a terminal is irrelevant to it.
type Transport int

const (
	TransportAuto     Transport = iota // default: signal if deliverable, else in-place attach
	TransportAttach                    // --attach: in-place attach, emit only with a launch id, no confirmation
	TransportNoAttach                  // --no-attach: emit, never attach in place
)

// ConnectMode is which of the three interactive forms of `kc session` the caller asked for. The
// cobra --new/--ui flags resolve to these; they are mutually exclusive (enforced by cobra before
// RunE), so at most one is set and the zero value is bare `kc session`.
type ConnectMode int

const (
	// ConnectAuto is bare `kc session`: the automatic path. It reuses a live session in the calling
	// cwd when there is one AND a terminal to pick it in, else creates one there.
	ConnectAuto ConnectMode = iota
	// ConnectNew is `--new`: always create, never reuse, never a picker.
	ConnectNew
	// ConnectUI is `--ui`: always the two-tab picker, opening on New, and a loud error with no TTY.
	ConnectUI
)

// Deps are the injectable seams the modes depend on. Production wires real seams (NewDeps);
// tests inject fakes.
type Deps struct {
	// Pwd is the process working directory the mode was invoked in (os.Getwd in NewDeps), used
	// VERBATIM as the bare path's routing filter, as the Reconnect tab's initial-cursor match target,
	// and as the cwd a new session starts in when no --cwd overrides it. Empty when os.Getwd failed;
	// the modes treat an empty Pwd as a fatal precondition (D082).
	Pwd string
	// VSCodeWindowId identifies the VS Code window whose terminal this invocation was run in, read
	// ONCE per invocation from KUBECODER_VSCODE_WINDOW_ID in NewDeps (the Pwd precedent — a value
	// observed from the process inside the production constructor, so the modes stay testable without
	// touching the real environment). The extension mints it per window and injects it into the
	// terminals that window creates.
	//
	// It travels on BOTH emitting routes — the create and the open-existing — so the open-session
	// signal names the window that asked, and only that window opens a panel. Empty is the NORMAL
	// case, not an error: a plain pod shell, or a window whose extension has not activated yet. An
	// empty id is accepted by every subscriber, i.e. it opens everywhere, which is the pre-R1
	// behaviour.
	//
	// It is also the discriminator finishSignalPath keys its not-deliverable message on: `kc` cannot
	// tell "nothing is listening" from "a window is listening but declined" — but it always knows
	// whether it sent an id, and that is enough to keep the line true either way.
	VSCodeWindowId string
	// VSCodeLaunchId identifies the ONE VS Code panel the extension launched this invocation in, read
	// ONCE per invocation from KUBECODER_VSCODE_LAUNCH_ID in NewDeps (the VSCodeWindowId precedent).
	// The extension mints it per press of Start Claude Session and injects it into that panel's own
	// environment, so it names a panel rather than a window.
	//
	// It rides every emitting route beside the window id, and on the `--attach` transport its
	// PRESENCE is what makes the emit happen at all: the panel's own `kc` cannot tell the extension
	// which session the picker landed on any other way, so with a launch id both picker outcomes emit
	// and the extension records the name against that panel. Empty — every invocation the extension
	// did not launch — keeps `--attach` emitting nothing, which is what leaves an operator's own
	// `kc session --attach` in their own terminal exactly as it was.
	VSCodeLaunchId string
	// Client is the localhost sub-path client.
	Client localclient.Client
	// EmitClient carries the reconnect arm's ADVISORY open-session emit (openExisting under --attach)
	// and nothing else. It is the same surface under a SHORT deadline (reconnectEmitTimeout, seams.go):
	// that emit's error is dropped and its deliverability unread, so a daemon that accepts the
	// connection and then never answers must not hold the tmux attach for Client's 10 s. Every other
	// call keeps Client — List and Cwds decide whether the picker runs at all, Start creates the very
	// session being attached, and the auto/--no-attach open-existing's deliverability picks the
	// transport; failing any of those fast would turn a merely busy daemon into a failed command.
	EmitClient localclient.Client
	// Transport is where a selected session opens (auto/attach/no-attach), resolved from the cobra
	// --attach/--no-attach flags. The zero value is TransportAuto (the default behaviour).
	Transport Transport
	// RunPicker runs the Bubble Tea program to completion and returns the final model (so the
	// caller reads the tabApp's outcome). Production wires tea.NewProgram(...).Run() over the real
	// stdio (seams.go); the alternate screen rides the model's own View, not the program's options.
	// Tests drive the model headlessly (Update/View).
	RunPicker func(m tea.Model) (tea.Model, error)
	// Out / Err are the picker UI / error sinks (the modes are a CLI, not the worker server —
	// they print to stdout/stderr, never slog).
	Out io.Writer
	Err io.Writer
	// Attach execs `tmux attach -t =<name>` (replacing the process image in production; tests
	// record the requested name instead).
	Attach func(name string) error
	// IsTTY reports whether a real terminal is attached. It gates BOTH of the things in this surface
	// that need one, and in both cases as a PRE-check:
	//
	//   - every path that would construct the tea.Program — bare `kc session` creates instead of
	//     picking without one (PD-1) and `--ui` errors out, so the program is NEVER constructed
	//     without a terminal;
	//   - every path that would exec the tmux attach — `--attach` refuses in Connect and the auto
	//     not-deliverable fallback prints instead (finishSignalPath), so Attach is NEVER called
	//     without a terminal.
	//
	// The second one has to be a pre-check rather than error handling around Attach: the production
	// seam is a syscall.Exec (attachTmux, seams.go), which SUCCEEDS here — tmux starts, and it is
	// tmux, after this process image is gone, that discovers there is no terminal, prints its own
	// `open terminal failed: not a terminal` and owns the exit code. Nothing downstream of the seam
	// can recover that.
	IsTTY func() bool
	// AttachedNames returns the set of tmux session names that currently have a client attached
	// (WK-01). Every entrypoint that could OPEN a session reads it ONCE per invocation and threads it
	// down: the Reconnect tab hides an already-attached session, and the bare path excludes it from
	// the running-in-cwd routing (#139) — reconnecting to, or auto-opening, a session already open in
	// another terminal is not useful. `kc session attach <name>` is the deliberate escape hatch for a
	// second client and carries no such seam at all (AttachDeps, attach.go). Production queries the
	// local tmux server; a query error degrades to an empty set (show all). A nil map hides nothing.
	AttachedNames func() map[string]bool
	// LaunchCwd / LaunchCwdSet carry the `--cwd <path>` override (slice 050, WK-05). When
	// LaunchCwdSet is true every create in the invocation launches there instead of in the pwd, and
	// the New tab aims at that folder (see buildFolderEntries); presence is detected via cobra's
	// Flags().Changed("cwd"), so `--cwd ""` forces "" (→ env.cwd default). LaunchCwd holds the flag
	// value AS GIVEN — every consumer reads it through resolvedLaunchCwd, which makes a relative
	// value absolute against Pwd. Both default to the zero value = "no override; create in the pwd".
	LaunchCwd    string
	LaunchCwdSet bool
	// OmitCurrentFolder is the `--omit-current-folder` flag (R2): the New tab is built without its
	// appended `Current folder (…)` row. It suppresses that row and nothing else — the row keys on the
	// target resolving to the pwd, never on how the target was named, so `--cwd .` is suppressed like
	// no flag at all while a `--cwd` naming another folder keeps its `Requested folder (…)` row. It
	// carries no mutual exclusion with `--cwd`, and it is honoured even when the row was the tab's only
	// one (buildFolderEntries).
	OmitCurrentFolder bool
}

// resolvedLaunchCwd turns the `--cwd <path>` flag value into the launch cwd that leaves the CLI: a
// RELATIVE value is made absolute against the CALLER's process working directory (Pwd), so
// `kc session --cwd sub` run in /work/Repo launches in /work/Repo/sub rather than /work/sub (#244).
//
// Resolving here is what keeps two different relative-path semantics from colliding at one rule: the
// worker's single normaliser (config.ResolveLaunchCwd, D091) joins a relative cwd onto /work, which is
// RIGHT for the New tab's candidates (they are /work-relative by design, D087/D091) and WRONG for this
// flag, which the operator types against their own shell cwd. Sending an absolute path makes the flag
// immune to that join; the worker-side rule is untouched, and tab-chosen launch cwds never come
// through here.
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

// launchTarget is the cwd a create on this invocation starts in: the resolved `--cwd` when the flag
// was given, else the caller's pwd. `--cwd ""` deliberately yields "" rather than the pwd — that is
// how the operator asks for the env's configured default (WK-05).
func (d Deps) launchTarget() string {
	if d.LaunchCwdSet {
		return d.resolvedLaunchCwd()
	}
	return d.Pwd
}

// folderTarget is the folder the New tab is aimed at: the resolved `--cwd` when the flag NAMED one,
// else the caller's pwd. It differs from launchTarget only on `--cwd ""`, which is set but names no
// folder — it is the worker-side "use the env.cwd default" form, which the tab can neither render nor
// match, so that tab treats it as no target given (CT-09/CT-27) and falls back to the pwd.
//
// This decides only WHICH folder the tab aims at. Whether the resulting row is pre-selected is a
// separate test made against the pwd inside buildFolderEntries, so a `--cwd` that resolves back to
// the caller's own pwd behaves exactly as no flag at all.
func (d Deps) folderTarget() string {
	if d.LaunchCwdSet && d.resolvedLaunchCwd() != "" {
		return d.resolvedLaunchCwd()
	}
	return d.Pwd
}

// Connect is the whole interactive `kc session` surface — bare, `--new` and `--ui` (R1). It decides
// where the invocation goes and returns a process exit code; every effect runs through the shared
// tail (startInCwd / openExisting / applyOutcome).
//
// The routing in full:
//
//   - `--new`: create in the launch target. No list, no picker, no TTY requirement of its own.
//   - `--ui`: always the two-tab picker, opening on New whatever the session counts, reusing nothing
//     automatically (locked decision 1). Without a TTY it is a loud non-zero error rather than a
//     silent fallback — the operator asked for the UI by name.
//   - bare WITHOUT a TTY: create in the launch target, consulting nothing (PD-1). Bare and `--new`
//     are indistinguishable without a terminal — there is no way to offer the reuse — so they
//     collapse onto one behaviour rather than bare silently opening a session a script never chose.
//   - bare WITH a TTY: route on runningInCwd (the RUNNING, not-already-attached, non-headless
//     sessions in the CALLING cwd). 0 → create in the launch target, with no picker and no candidate
//     fetch. ≥1 → the picker opening on Reconnect with its cursor on the most-recently-active in-cwd
//     row, so a reflexive Enter reaches the session the operator is standing in and the rest of the
//     environment is one arrow key away (Q2/Q2a).
//
// It fails loudly on an empty pwd FIRST (D082): an unknown pwd would mis-scope the routing count and
// start a session in the wrong place. The attached-set is read ONCE per invocation and threaded down,
// so no invocation queries tmux twice.
//
// Both no-terminal REFUSALS — `--ui` and `--attach` — are hoisted here, ahead of the routing, and
// that placement is the point: each is a precondition on the whole invocation, so a refusal exits
// non-zero having created NOTHING. A `--attach` check pushed down to where the attach actually
// happens (startInCwd's arm) would fire only after Client.Start had already created a session,
// which is the same false-failure-with-a-side-effect this guard exists to remove. `--ui` is tested
// first because it names the mode the invocation IS where the transport only modifies it, so
// `kc session --ui --attach` without a terminal keeps reporting the `--ui` failure (CT-10).
func Connect(d Deps, mode ConnectMode) int {
	if d.Pwd == "" {
		fmt.Fprintln(d.Err, "cannot determine working directory")
		return 1
	}

	if !d.IsTTY() {
		if mode == ConnectUI {
			// It must not recommend `kc session attach <name>`: that mode refuses without a terminal
			// too, so a caller reading this line has no terminal to run it in either.
			fmt.Fprintln(d.Err, "kc session --ui needs a terminal; run `kc session` or `kc session --new` to create one non-interactively")
			return 1
		}
		if d.Transport == TransportAttach {
			fmt.Fprintln(d.Err, "kc session --attach needs a terminal to attach in; drop --attach to create a session non-interactively")
			return 1
		}
	}

	switch mode {
	case ConnectNew:
		return startInCwd(d, d.launchTarget())

	case ConnectUI:
		resp, err := d.Client.List()
		if err != nil {
			fmt.Fprintln(d.Err, "failed to list sessions:", err)
			return 1
		}
		return runPicker(d, tabNew, resp, d.AttachedNames())

	default: // ConnectAuto — bare `kc session`
		if !d.IsTTY() {
			return startInCwd(d, d.launchTarget())
		}
		resp, err := d.Client.List()
		if err != nil {
			fmt.Fprintln(d.Err, "failed to list sessions:", err)
			return 1
		}
		attached := d.AttachedNames()
		if len(runningInCwd(resp, d.Pwd, attached)) == 0 {
			return startInCwd(d, d.launchTarget())
		}
		return runPicker(d, tabReconnect, resp, attached)
	}
}

// runPicker resolves BOTH tabs' rows, runs the program and applies its outcome. It is the ONE
// construction path behind both picker entries — bare-on-a-TTY with ≥1 in-cwd session, and `--ui` —
// which differ only in the tab they open on and, through it, in the Reconnect cursor. Both must
// supply both tabs: a tab built from nothing is resident in name only, and an operator on the bare
// path would have no way to create from the picker at all, now that the synthetic `Start new session`
// row is gone and New is the new-session path (locked decision 5).
//
// The candidate fetch lives HERE rather than under `--ui`, because it belongs to every path that
// builds the New tab — and only to those: the bare 0-branch creates without a picker and must not pay
// for a fetch it never uses. It never hard-fails (PD-2): a fetch error or an empty candidate list
// still yields a usable New tab, because buildFolderEntries offers the target row — unless
// `--omit-current-folder` suppressed it, the one input that leaves the tab on its empty state. Any
// warning is carried INTO the program and printed once the terminal is restored — a stderr write into
// a live alt-screen frame corrupts it.
func runPicker(d Deps, tab tabKind, resp contracts.SessionListResponse, attached map[string]bool) int {
	sessions := buildSessionRows(resp, attached)
	sessionCursor := 0
	if tab == tabReconnect {
		sessionCursor = cwdRowCursor(sessions, d.Pwd)
	}

	warning := ""
	cands, err := d.Client.Cwds()
	if err != nil {
		warning = fmt.Sprintf("warning: could not fetch launch-folder candidates: %v", err)
		cands = nil
	}
	folders, folderCursor := buildFolderEntries(cands, d.folderTarget(), d.Pwd, d.OmitCurrentFolder)

	final, runErr := d.RunPicker(newTabApp(tabAppInput{
		folders:       folders,
		folderCursor:  folderCursor,
		sessions:      sessions,
		sessionCursor: sessionCursor,
		tab:           tab,
		now:           time.Now(),
		warning:       warning,
	}))
	if runErr != nil {
		// A program construction/runtime failure (NOT a clean Esc) degrades to a create in the launch
		// target with a visible warning rather than dead-ending (WK-04). The writes are safe here:
		// RunPicker has returned, so no alt-screen program is holding the terminal. The carried warning
		// is printed too — the program never got to hand it back in an outcome.
		if warning != "" {
			fmt.Fprintln(d.Err, warning)
		}
		fmt.Fprintln(d.Err, "warning: session picker failed, creating a new session in the current folder:", runErr)
		return startInCwd(d, d.launchTarget())
	}
	return applyOutcome(d, final.(tabApp).outcome)
}

// runningInCwd returns the RUNNING sessions recorded in pwd that are NOT already client-attached: a
// verbatim absolute-string compare on cwd, a state==running filter, the attached-set filter, and the
// headless exclusion. `attached` is the tmux-local attached-session set; a nil map hides nothing. It
// drives the bare-on-a-TTY 0/≥1 decision ONLY (Q1/Q2/WK-13) — the Reconnect tab is a CROSS-FOLDER
// list built by buildSessionRows, so this predicate's filter set is a strict subset of that tab's
// rows.
//
// The attached filter mirrors the tab's (WK-01) onto the automatic decision with NO special case
// (#139): when EVERY running in-cwd session is attached the count is 0 and bare `kc session` creates
// fresh, which is what the picker would have offered anyway.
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
// connect CLI's routing and Reconnect tab EXCLUDE: a headless session has no tmux to attach, so it is
// never a reconnect/open target (slice 075). It still appears on the unified wire list with its mode;
// the exclusion is a client-side filter, so no wire contract changes.
func isHeadless(v contracts.SessionView) bool {
	return v.Mode == contracts.SessionModeHeadless
}

// buildSessionRows builds the Reconnect tab's rows: the tracked sessions across EVERY folder (locked
// decision 2 — the tab is always the full cross-folder list, with no per-folder scoping toggle),
// restricted to RUNNING sessions (a reconnect only makes sense for a live session — a stopped one
// would route into an open against dead tmux) that are NOT already client-attached (WK-01 —
// `attached` carries the tmux-local attached-session set; a nil map hides nothing) and not headless,
// re-sorted most-recently-active first so the order never depends on the caller.
//
// It appends NO synthetic row: `Start new session` and `Exit` are gone (locked decision 5 — New is
// the new-session path, Esc is exit), so an empty result is genuinely empty and the tab bar renders
// `Reconnect (0)` rather than a fallback list.
func buildSessionRows(resp contracts.SessionListResponse, attached map[string]bool) []sessionRow {
	views := make([]contracts.SessionView, 0, len(resp.Sessions))
	for _, v := range resp.Sessions {
		if v.State == contracts.SessionStateRunning && !attached[v.Name] && !isHeadless(v) {
			views = append(views, v)
		}
	}
	sort.SliceStable(views, func(i, j int) bool {
		return views[i].LastActivityAt.After(views[j].LastActivityAt)
	})

	rows := make([]sessionRow, 0, len(views))
	for _, v := range views {
		rows = append(rows, sessionRow{
			title:          v.Title,
			cwd:            v.Cwd,
			lastActivityAt: v.LastActivityAt,
			name:           v.Name,
		})
	}
	return rows
}

// cwdRowCursor is the Reconnect tab's initial cursor on the BARE path: the index of the first row
// recorded in the calling cwd. The rows are most-recently-active first, so the first match IS the
// most recently active one — a reflexive Enter reaches the session the operator is standing in, and
// the rest of the environment is one arrow key away (Q2a). `--ui` does not use it: that path opens on
// New and its Reconnect cursor stays on the list's own first row (locked decision 1).
//
// The bare path only reaches the picker when runningInCwd found at least one such session, and that
// predicate's filter set is a subset of these rows', so a match is guaranteed there. It degrades to
// the first row rather than to an out-of-range index if it ever is not.
func cwdRowCursor(rows []sessionRow, pwd string) int {
	for i, r := range rows {
		if r.cwd == pwd {
			return i
		}
	}
	return 0
}

// applyOutcome performs the program's decision — and is the ONLY place that does. Every effect runs
// here, after the program has returned and Bubble Tea has restored the terminal: the localhost
// Start/Open calls, the tmux attach exec (which replaces the process image, so it must run on a
// clean tty outside the alternate screen), and every stderr write. A warning raised before the
// program is carried through it in the outcome and printed here, on the restored terminal — a stderr
// write into a live alt-screen frame would corrupt it.
//
// Only outcomeCreate carries a cwd to start in, so a close can never reach a Start.
func applyOutcome(d Deps, o outcome) int {
	if o.warning != "" {
		fmt.Fprintln(d.Err, o.warning)
	}
	switch o.kind {
	case outcomeCancel:
		return 0 // Esc / Ctrl+C on either tab — close doing nothing
	case outcomeCreate:
		return startInCwd(d, o.cwd)
	default: // outcomeOpen
		// A cross-folder pick opens in the session's OWN cwd: the open-existing route carries the
		// cwd from the registry.
		return openExisting(d, o.name)
	}
}

// startInCwd creates a fresh session in the resolved launch cwd and applies the transport
// (WK-08/10/16):
//   - --attach: attach in place, no confirmation, and emit ONLY when the invocation carries a launch
//     id. Without one the emit is suppressed (no double-open); with one the panel the extension
//     launched is the thing being attached, so the signal tells it which session landed there rather
//     than asking for a second panel — and the deliverability it reports is not consulted. It is
//     reached only on a terminal — Connect refuses `--attach` without one before any create;
//   - auto/--no-attach: create emitting, then hand the transport decision to finishSignalPath.
func startInCwd(d Deps, cwd string) int {
	if d.Transport == TransportAttach {
		op, _, err := d.Client.Start(cwd, d.VSCodeWindowId, d.VSCodeLaunchId, d.VSCodeLaunchId == "")
		if err != nil {
			fmt.Fprintln(d.Err, "failed to start session:", err)
			return 1
		}
		return attachInPlace(d, op.Name)
	}
	op, deliverable, err := d.Client.Start(cwd, d.VSCodeWindowId, d.VSCodeLaunchId, false)
	if err != nil {
		fmt.Fprintln(d.Err, "failed to start session:", err)
		return 1
	}
	return finishSignalPath(d, op.Name, deliverable)
}

// openExisting opens an EXISTING session by name and applies the transport (WK-09/10/16):
//   - --attach with NO launch id: skip the signal entirely and attach in place (no emit, no
//     confirmation);
//   - --attach WITH a launch id: emit first so the extension learns which session landed in the panel
//     it launched, then attach in place exactly as before — no confirmation, and deliverability
//     unread. Unlike the create arm, this route makes no daemon call at all without the launch id, so
//     the emit is a round-trip newly acquired here and it can fail (a stale Reconnect row is a 404 →
//     ErrNotFound; the daemon may not answer). A failed emit is IGNORED and the attach proceeds:
//     nothing that succeeds today may start failing because the channel was added, and the whole cost
//     is that the extension does not learn this one session's name — today's behaviour exactly. That
//     is why the error is dropped here rather than joining the `return 1` arm below it, and why it
//     rides EmitClient's short bound rather than Client's 10 s: a daemon that accepts the connection
//     and never answers is abandoned there, because a stalled emit is worth exactly what a failed one
//     is;
//   - auto/--no-attach: hit the open-existing route, then hand the transport decision to
//     finishSignalPath (the in-place attach it may choose is cwd-agnostic via tmux).
//
// It runs only on a terminal: its one caller chain is applyOutcome <- runPicker, and the picker is
// never constructed without one.
func openExisting(d Deps, name string) int {
	if d.Transport == TransportAttach {
		if d.VSCodeLaunchId != "" {
			_, _ = d.EmitClient.OpenExisting(name, d.VSCodeWindowId, d.VSCodeLaunchId)
		}
		return attachInPlace(d, name)
	}
	deliverable, err := d.Client.OpenExisting(name, d.VSCodeWindowId, d.VSCodeLaunchId)
	if err != nil {
		fmt.Fprintln(d.Err, "failed to open session:", err)
		return 1
	}
	return finishSignalPath(d, name, deliverable)
}

// finishSignalPath is the shared transport tail for the emitting create / open-existing paths:
//   - deliverable -> print the VS Code confirmation and exit 0 (no in-place attach), WK-08/09/15;
//   - not deliverable + no-attach -> print the honest line for what `kc` actually knows and exit 0
//     (never the "Opening…" line, never silent), Q2/WK-16;
//   - not deliverable + auto ON A TERMINAL -> fall back to an in-place tmux attach, no message, WK-10;
//   - not deliverable + auto with NO terminal -> print and exit 0.
//
// That last arm is what keeps PD-1 whole. Without a terminal there is no attach to fall back to, and
// execing one anyway is not a degraded attempt — it is tmux emitting `open terminal failed: not a
// terminal` and exiting 1 out of an invocation whose create fully SUCCEEDED, which is exactly the
// scripted caller PD-1 was ruled for. The create is reported, on this process's own message and its
// own exit code.
//
// It gets its OWN line rather than reusing --no-attach's, because the two callers differ in the one
// thing the line is for — the advice. --no-attach's "Re-run `kc session`" is sound for an operator
// who declined the attach and can run it again; pointed at a caller with no terminal it would loop
// them straight back here. So the shared half (the create succeeded, no panel appeared) is worded
// the same and the advice diverges: name the session and the one command that reaches it.
//
// # Both printing arms branch on the window id `kc` itself sent
//
// Deliverability is routing-aware, so not-deliverable now has TWO causes and they are
// indistinguishable from here: (1) nothing is subscribed at all — a bare pod shell; (2) subscribers
// ARE connected and none accepted this signal, because the calling terminal carries a window id no
// live window declared. Cause (2) is ordinary rather than exotic: a terminal restored across a VS
// Code window reload keeps the PREVIOUS activation's KUBECODER_VSCODE_WINDOW_ID.
//
// The worker reports one bool and no cause, and none of the carriers widens to add one. But `kc`
// holds the discriminator that matters locally, for free — whether IT sent a window id:
//
//   - sent none  -> every subscriber accepts, so not-deliverable is EXACTLY cause (1). Say outright
//     that nothing is listening; it is certain.
//   - sent one   -> the causes are indistinguishable. Do not claim nothing is listening, and do not
//     advise re-running from this terminal — its environment still carries the same
//     stale id, so that reproduces the outcome. Point at a fresh terminal in the
//     wanted window, or the attach that works regardless.
//
// The D103 non-atomic caveat applies to every line here: the count and the fan-out are not atomic
// with a concurrent subscribe, so a rare no-open is still possible under either branch.
func finishSignalPath(d Deps, name string, deliverable bool) int {
	if deliverable {
		fmt.Fprintf(d.Out, "Opening session %q in VS Code…\n", name)
		return 0
	}
	if d.Transport == TransportNoAttach {
		if d.VSCodeWindowId == "" {
			fmt.Fprintf(d.Out, "Started session %q, but no VS Code window is listening. Re-run `kc session` to open it.\n", name)
			return 0
		}
		fmt.Fprintf(d.Out, "Started session %q, but no listening VS Code window matched this terminal's window id. Re-run `kc session` from a fresh terminal in the window you want it in, or run `kc session attach %s`.\n", name, name)
		return 0
	}
	if !d.IsTTY() {
		if d.VSCodeWindowId == "" {
			fmt.Fprintf(d.Out, "Started session %q, but no VS Code window is listening and there is no terminal to attach in. Run `kc session attach %s` from a terminal to reach it.\n", name, name)
			return 0
		}
		fmt.Fprintf(d.Out, "Started session %q, but no listening VS Code window matched this terminal's window id, and there is no terminal to attach in. Run `kc session attach %s` from a terminal to reach it.\n", name, name)
		return 0
	}
	return attachInPlace(d, name)
}

// attachInPlace execs `tmux attach` for the named session in the calling terminal (the
// signal-not-accepted fallback / --attach path). It prints no confirmation — the session is right
// there. "Not accepted" covers both not-deliverable causes: no subscriber at all, and subscribers
// none of which would act on this signal's window id.
//
// Every caller has already established that a terminal exists, and that is a precondition of calling
// it rather than something it re-checks: the --attach arms of startInCwd/openExisting sit behind
// Connect's up-front refusal, finishSignalPath's fallback behind its own IsTTY test, and
// openExisting is reachable only through applyOutcome <- runPicker, which only ever runs on a
// terminal. Its error branch therefore covers a genuine exec failure (no tmux on PATH), never a
// missing terminal — see Deps.IsTTY for why the latter could not be caught here anyway.
func attachInPlace(d Deps, name string) int {
	if err := d.Attach(name); err != nil {
		fmt.Fprintln(d.Err, "failed to attach:", err)
		return 1
	}
	return 0
}

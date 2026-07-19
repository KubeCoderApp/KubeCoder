# The connect CLI

The `kc` CLI's `session` category gives the operator an in-terminal way to reach sessions. There is
**one** interactive connect verb — bare `kc session`, whose `--new` / `--ui` flags select among its
three forms — beside the non-interactive `kc session attach <name>` (the entrypoint the VS Code
extension's terminals run; see [attach.md](attach.md)) and the read-only `kc session list` (below).
All of them are short-lived foreground HTTP clients of the localhost sub-path; they add no
worker→controller surface (D002). `internal/sessioncli` holds the decision logic.

There is no `create` and no `reconnect` verb. `kc session` carries its own `RunE` **and**
`Args: cobra.NoArgs`, so an unmatched first token cannot be absorbed as a positional and silently
connect: `kc session create` is a usage error — cobra's `Error:` line plus the usage block on stderr,
exit 2 — exactly as any other stray argument is.

The **headless-drive** verbs (`create-headless`/`send`/`interrupt`/`status`/`end`) live under the
same `kc session` category but drive the programmatic engine, not tmux — see
[headless-cli.md](headless-cli.md). This doc covers only the tmux/attach connect surface.

**Headless sessions are excluded from every connect path.** A headless session has no tmux to attach,
so it is never an open target: every entry whose `mode` is `headless` is filtered out of **both**
in-worker readings of the list — the bare path's running-in-cwd routing count (`runningInCwd`) and
the picker's Reconnect tab (`buildSessionRows`). `isHeadless` is a **client-side** filter: the entry
still appears on the unified wire list carrying its mode, and no wire contract changes.

The localhost list the CLI reads is **itself unified across both kinds**
([../api/localhost-subpath.md](../api/localhost-subpath.md)), so this filter is what keeps the
connect paths interactive-only — it does real work on both readings, not belt-and-suspenders. It
cannot dead-end anything: an emptied Reconnect tab is simply an empty list (the tab bar reads
`Reconnect (0)`), and the New tab beside it still creates.

## `kc session list` — the one cross-kind connect-side verb

`kc session list` is **read-only**: it lists, and never creates, attaches, or opens anything. It is
the one `kc session` connect-side verb that deliberately **shows** headless sessions. The connect
paths filter them out (above) because a headless session has no tmux to attach — but a *list* that
hid them would hide exactly the sessions `create-headless`/`send`/`status`/`end` operate on. Every
row therefore carries its **`mode`** (`interactive` | `headless`) as a column, beside the name, state
(`running` | `stopped`), directory, relative last activity, and the best-effort summary where one
exists. A row's state column is the list view's own `state`: a `SessionView` carries no `attached`
field, so the list never renders `kc session status`'s `Connected` / `Not connected` line.

`List` applies **no** filter of its own — no state filter, no attachment filter, no mode filter — so
it is also the only connect-side verb through which a **stopped** session is visible at all (see
[the Reconnect tab](#the-reconnect-tab) below).

Its output follows the [`kc project list`](../project.md) conventions: hand-rolled aligned columns by
default, `--output=json` for a bare indented JSON array. The two formats' failure paths are identical
— a failed list call is a `failed to list sessions:` line on stderr and a non-zero exit in both. An
empty list is the plain `no sessions` line on stdout (exit 0), or `[]` under `--output=json` — never
`null`, and never the human line.

The JSON rows are `SessionView` — the wire type the localhost list already serves — emitted
**verbatim**, mirroring `kc session status --output=json` (which emits its `StatusSnapshot` shape
verbatim). This is the deliberate counterpart to `kc project list`, whose JSON is a *local* struct:
that command is pure-local, so its JSON is a machine-readable format of its own invention, whereas a
session row originates as a wire type. The command adds no wire surface — it is a client of the
existing route.

The column vocabulary (Session / Mode / State / Directory / Last activity) matches `kc session
status`'s field labels, and the directory and last-activity cells render through the same shared
helpers the picker uses (`displayCwd`'s relative-under-`/work` form, D087; the relative-age
humanizer). Rows are rendered in the order the daemon returned them — the localhost list is already
merged across both kinds and sorted **most-recently-active first** (`drive.Coordinator.ListLocal`),
so the CLI does not re-sort.

## The three interactive forms

`--new` and `--ui` are **mutually exclusive** (`MarkFlagsMutuallyExclusive`, so setting both is a
cobra usage error raised *before* `RunE`: the `Error:` line plus the usage block on stderr, exit 2);
neither set is bare `kc session`. `Connect` fails loudly on an **empty pwd first** (D082) — an
unknown pwd would mis-scope the routing count and start a session in the wrong place.

- **`--new`** — create in the launch target, and nothing else: no list call, no picker, no TTY
  requirement of its own (`--attach` still imposes one).
- **`--ui`** — always the two-tab picker, opening on **New** whatever the session counts, reusing
  nothing automatically. Without a terminal it is a **loud non-zero error**, not a silent fallback,
  because the operator asked for the UI by name: one stderr line naming the three ways forward —
  `kc session`, `kc session --new`, and `kc session attach <name>` — and exit 1.
- **bare `kc session`** — on a terminal it routes on `runningInCwd`: the **running**,
  **not-already-attached**, **non-headless** sessions recorded in the **calling cwd**. **0** → create
  in the launch target, with no picker and no candidate fetch. **≥1** → the picker opening on
  **Reconnect**, with its cursor on the most-recently-active such row *in the calling cwd*
  (`cwdRowCursor`).

**Why there is no "exactly 1 → open it directly" arm.** The operator ruled the routing down to a
single 0/≥1 test: the picker opens for *any* running in-cwd session. What the deleted arm did, a
reflexive Enter now does — the lone session is already under the cursor. What it could not do is what
the picker adds: the rest of the environment sits one `↓` away rather than out of reach. The price is
that one keystroke; the gain is that a folder holding one session and a folder holding three behave
identically.

`--ui` does not use the cwd-aware cursor: it opens on New, and its Reconnect cursor stays on the
list's own first row.

**The attached-set is read once per invocation** and threaded down (`Deps.AttachedNames`), so no
invocation queries tmux twice — the bare path reads it before its routing predicate and hands the
same map to the picker.

### Without a TTY, bare `kc session` never reuses

TTY detection is a **real-terminal check**: the `IsTTY` seam uses `term.IsTerminal`, not the
`os.ModeCharDevice` idiom, so a character device that is not a terminal — notably `/dev/null` —
reports **non-interactive** (WK-03).

It gates the **two** things in this surface that need a terminal, and in both cases as a *pre*-check:

- every path that would construct the **Bubble Tea program**, so the program is never constructed
  without a terminal;
- every path that would exec the **tmux attach**, so `--attach` refuses and the auto fallback prints
  instead — the seam replaces the process image, so this one could not be error handling even if it
  wanted to be (see [Transport](#transport--where-a-session-opens-d103) below).

Without a TTY, bare `kc session` **creates a fresh session in the caller's cwd** (or `--cwd`),
consulting nothing — whatever running unattached sessions sit there. Bare and `--new` are
indistinguishable without a terminal, and `runningInCwd` is consulted only on the TTY path.

This rule **replaces a reuse-based reading**: the slice's design note had bare `kc session` and
`--new` "keep working non-interactively (**reuse** / create in cwd)", and before the rework a no-TTY
bare `kc session` with exactly one running in-cwd session opened it. The operator ruled the reuse
half out (2026-07-19). Rather than offer a reuse nobody can see, the no-TTY path collapses the two
forms onto one behaviour, so bare `kc session` never silently opens a session a script did not name.
Three consequences were put to the operator and accepted:

- the pre-rework exactly-1 no-TTY behaviour **changed** — a script that used to open the lone running
  in-cwd session now creates a fresh one;
- a script calling bare `kc session` **in a loop accumulates sessions**;
- **`kc session attach <name>`** is the non-interactive way to reach a specific existing session.

**What that create reports.** It exits **0**, on the CLI's own message. With nothing that would open
the signal and no terminal to fall back into, it prints one line naming the created
session and the command that reaches it (`kc session attach <name>`, from a terminal). It
deliberately does **not** reuse `--no-attach`'s line: that one advises re-running `kc session`, which
is sound for an operator who declined the attach and would loop a caller with no terminal straight
back to where it started. Like `--no-attach`'s, this line branches on whether `kc` sent a window id
(see [Transport](#transport--where-a-session-opens-d103)); the `kc session attach` remedy is the same
either way. `--attach` in the same no-terminal setup **refuses** instead (below).

## Transport — where a session opens (D103)

Transport is **orthogonal** to which form ran: `--attach` / `--no-attach` combine with bare, `--new`
and `--ui` alike, and both a create and an open-existing end in the same tail.

By default the CLI **signals** the extension rather than attaching in the calling terminal: on create
it emits the open-session signal (via the localhost create route), on opening an existing session it
hits `POST /local/sessions/{name}/open` (see
[../api/localhost-subpath.md](../api/localhost-subpath.md)). If the signal is **deliverable** it
prints a short confirmation (`Opening session "<name>" in VS Code…`) and
exits 0 without attaching; if **not** deliverable it falls back to attaching in the calling terminal
— **when there is a terminal to attach in**. With
none, there is nothing to fall back into, so it prints and exits 0 instead (above).

**Deliverable means "some connected subscriber would ACCEPT this signal"** (D143), not "a subscriber
is connected". Both routes carry the **originating VS Code window id** — read once per invocation from
`KUBECODER_VSCODE_WINDOW_ID` into `Deps.VSCodeWindowId` (the `Pwd` constructor-observation
precedent), so one read serves both — and a subscriber declares the window it speaks for when it
subscribes. A subscriber accepts iff the signal carries no window id, or the subscriber declared
none, or the two are equal; the worker counts only those. See
[the deliverability rule](../api/localhost-subpath.md#deliverability-is-routing-aware-d143).

So there are **two** ways a signal is not deliverable, and only the first used to exist:

1. **nothing is subscribed** — a bare pod shell with no extension. Still works: the fallback attaches.
2. **subscribers are connected and none accepts** — the calling terminal carries a window id no live
   window declared. The ordinary way in is a **window reload**: terminals restored across one keep
   the previous activation's `KUBECODER_VSCODE_WINDOW_ID`.

- `--attach` forces an in-place attach **and** suppresses the emit entirely (no double-open),
  regardless of subscriber, with no confirmation. It **needs a terminal**: without one it is a loud
  non-zero refusal naming what to drop, on the `--ui` precedent — the operator asked for the attach
  by name, so it is not silently degraded into something else.
- `--no-attach` still emits but **never** falls back to an in-place attach: deliverable → the
  confirmation; not deliverable → a **distinct honest line** (never the false "Opening…" line, never
  silent). That line **branches on the window id `kc` itself sent**, because that is the only
  discriminator it holds — the worker returns one deliverability bool and no cause, and none of the
  carriers (`StartResponse`, `OpenResponse`, both `Client` methods, `finishSignalPath`) widens to add
  one:
  - **no window id sent** → every subscriber would have accepted, so not-deliverable is *certainly*
    cause (1). The line says outright that no VS Code window is listening and to re-run `kc session`.
  - **a window id sent** → causes (1) and (2) are indistinguishable locally. The line does **not**
    claim nothing is listening, and its remedy is not "re-run here" — this terminal's environment
    still carries the same id, so that reproduces the outcome. It points at a fresh terminal in the
    wanted window, or `kc session attach <name>`, which works under either cause.

  The **no-terminal** line (the auto path with nowhere to attach) branches the same way for the same
  reason; its `kc session attach` remedy already held under both causes, so only the claim changes.
- The two are **mutually exclusive** (both set is a cobra usage error: the `Error:` line plus the
  usage block on stderr, exit 2). They live on `session`; `session attach` carries neither.

**No path calls the tmux-attach seam without a terminal, and the check is always a *pre*-check.** The
production seam replaces the process image (`syscall.Exec`), so attaching without a terminal is not a
failure this process can catch and report: the exec *succeeds*, tmux starts, and it is tmux — after
the CLI's image is gone — that discovers the missing terminal, emits its own
`open terminal failed: not a terminal` and owns the exit code. Nothing downstream of the seam can
recover that. So both no-terminal rules are decided ahead of it: `--attach` refuses in `Connect`,
before the routing and before any create, and the auto fallback tests for a terminal in the shared
tail. Refusing `--attach` **up front** rather than where the attach happens is what keeps it from
exiting non-zero having already created a session — the same false-failure-with-a-side-effect the
auto path's rule removes. The picker's own attach paths need no rule of their own: the program is
never constructed without a terminal, so everything reachable through it already has one.

## The two-tab picker

The picker is **one alternate-screen Bubble Tea + Lipgloss program** (`tabApp`) holding **both tabs
resident**: **New**, the launch-folder rows a session is created in, and **Reconnect**, the
cross-folder rows an existing session is opened from. The library owns raw mode, key decoding,
in-place repaint, resize, and terminal cleanup, rather than hand-rolling them (which produced bugs).
It enters the alternate screen before the first frame and restores the main screen buffer on quit, so
the interaction takes the whole screen for its lifetime and gives it back — the operator's scrollback
is left as it was, with no picker frames behind it.

**Switching tabs repaints; it fetches and rebuilds nothing.** Both tabs' rows, both cursors and the
reference instant the relative last-activity renders against are resolved by the caller
(`runPicker`) before the program is constructed, so the program makes **no external call at all** and
neither tab can be caught mid-fetch — there is no fetch to catch. Both picker entries (bare with ≥1
in-cwd session, and `--ui`) go through that one construction path and supply **both** tabs: a tab
built from nothing would be resident in name only, and an operator on the bare path would have no way
to create from the picker at all.

The candidate fetch therefore lives in `runPicker` rather than under `--ui` — it belongs to every
path that builds the New tab, and only to those: the bare 0-branch creates without a picker and must
not pay for a fetch it never uses.

**The program decides; the caller acts.** It returns an *outcome* — open this session, create in this
cwd, cancel — and every effect that outcome implies runs after the program has quit and restored the
terminal (`applyOutcome`): the localhost create / open-existing calls, the `tmux attach` exec (which
replaces the process image, so it must land on a clean tty outside the alternate screen), and every
stderr write. A warning raised **before** the program travels through it in the outcome and is
printed afterwards; writing to stderr into a live frame would corrupt it.

Every external effect is an injectable seam (`Deps`) — the localhost client, the program runner, the
writers, the tmux-attach exec, the TTY detector, and the attached-session query — so the
routing/keymap/empty-list/Esc/no-TTY logic is fully unit-tested without a real terminal, tmux, or
network. Alt-screen entry itself is a program option rather than model state, so it is signed off on
a real terminal (LV-01), never asserted in the sandbox.

### Chrome, keys and the frame

The tab bar renders both labels — `New` and `Reconnect (<count>)`, each space-padded to ` Label ` —
with the selected one inverted onto a purple background and the other in a light foreground.
Reconnect carries its row count so an empty list reads `Reconnect (0)` rather than looking broken.

The whole keymap: **←/→** switch tabs, **↑/↓** (with their `k`/`j` aliases) move the *selected* tab's
cursor, **Enter** chooses, and **Esc**/**Ctrl+C** close. Both pairs **clamp** at their edges rather
than wrapping — with two tabs a wrap would read as a jump rather than a step — and each tab keeps its
**own** cursor, so switching away and back leaves the other tab's highlight where the operator left
it. Every other key falls through inert. There is no vim alias for the tab switch: `k`/`j` were
already bound before the rework, whereas a tab-switch alias would be a new binding rather than a
preserved one.

**Enter on an empty list does nothing** — one rule for both tabs, not a guard bolted onto one. In
practice only Reconnect ever empties; the New tab's builder always yields at least the target row.

**Esc means the same thing on both tabs**: close, having started and opened nothing (exit 0). The two
tabs share **one** closing outcome, and it is the kind that carries no cwd — only a create outcome
carries one — so a close can never reach a create.

Both tabs render the **same shape**, assembled in one place:

```
(blank)   ─┐
tab bar    ├─ glued to the TOP of the viewport
(blank)   ─┘
[↑]        only when rows are hidden above
rows…      the windowed row block, scrolling between the glued edges
[↓]        only when rows are hidden below
(blank)    one filler line, or as many as it takes to push the footer down
footer     glued to the BOTTOM of the viewport
```

The footer is the constant `Esc to cancel`, and **there is always at least one blank line above it**:
the footer is the frame's last line, never the line directly under a row. The two scroll indicators
sit **inside** the glued edges, because they mark the rows and so travel with the rows rather than
with the chrome.

**Every frame fits the viewport it knows.** The scroll budget is derived from the frame that is
actually rendered, rather than from hand-carried constants that drift away from it: one shared
non-row cost (`tabFrameFixedRows` — the three glued top lines, both scroll indicators, one filler
line and the footer) plus each tab's real per-row cost (a Reconnect row is two lines with a blank
separator *between* rows, so v rows cost 3v−1; a New row is one line, so v rows cost v). On any
terminal height the frame fits and the footer stays visible, down to a viewport too short for even
one row — which yields an **empty** window rather than forcing a row on screen, because an alternate
screen has no scrollback and a row past the bottom edge is **lost**, not scrolled. Shorter still and
the chrome alone stops fitting: the assembly never costs fewer than **five** lines — the three glued
top lines, one filler and the footer — plus one for each scroll indicator that renders. There the
frame drops **leading** lines, so the footer — the line the operator needs, and the one an alternate
screen would otherwise silently eat — always survives. (The exact height at which that bites is a
property of the frame assembled, not of the reserved fixed cost. The drop can only fire with an
**empty** row block — a row appears only once the height covers `tabFrameFixedRows` plus that row's
cost, which already exceeds the floor the drop needs — so the per-tab row costs never reach it. It is
keyed on the indicator count alone: heights ≤4, ≤5 and ≤6 for zero, one and two indicators, the same
on **both** tabs and always below `tabFrameFixedRows`.)

Reserving **both** indicators unconditionally is what keeps that arithmetic non-circular (whether
either appears depends on the very window being computed), at a deliberate one-row over-reservation:
whenever only one shows, its reserved row becomes an extra filler line. Priced out, the New tab shows
zero rows at heights 1–7 and its first row at 8; Reconnect shows zero at 1–8 and its first at 9.
Solving it exactly would need a fixed point to win one row on terminals under nine rows tall — not
worth the circularity, and the requirement (the frame fits, the footer stays visible, on **any**
height) holds either way.

The exception is a frame rendered **before the program knows its size**, which has no viewport to fit
and so renders unbounded. Bubble Tea reports the size only when its **output** is a terminal — while
the picker gates on **stdin** being one, so `kc session > file` never learns a size at all. Rendering
nothing until sized would blank that case permanently, so unbounded is the honest answer; it is the
one frame that may overflow. Where a size *is* coming, the sized re-render normally replaces the
frame before the renderer's next flush — normally, not always: it is a race with the flush tick, so
the worst case is a brief flicker rather than lost content.

### The Reconnect tab

Its rows are the tracked sessions across **every** folder — there is no per-folder scoping toggle —
restricted to sessions that are **running**, **not already client-attached** and **not headless**,
re-sorted most-recently-active first so the order never depends on the caller. It appends no
synthetic row: an empty result is genuinely empty.

**Stopped sessions are therefore not pickable at all**, and that is the deliberate consequence, not
an oversight. A pick can only ever route into an **open**, and nothing on that path revives a dead
session: the open-existing route is **signal-only** and creates nothing (D103), and the terminal it
opens runs `kc session attach`, which never creates either (see [attach.md](attach.md)) — so a
stopped pick would resolve to an open against dead tmux. Stopped sessions remain visible in
`kc session list`, which filters nothing.

**Hiding already-attached sessions (WK-01).** Reconnecting to a session that already has a client
attached from another terminal is not useful, so the tab hides it. Attachment is a **tmux-local**
determination — the CLI runs in the dev container beside the tmux server that hosts the sessions —
read through a `Deps` seam (production runs `tmux list-clients -F '#{client_session}'`; `SessionView`
gains no field and no wire contract changes). A tmux-query error degrades to an **empty set** (show
all): the goal is to hide attached sessions, so on doubt they are shown, never hidden.

**The bare path applies the same filter (#139)**, so a lone running in-cwd session that is already
open in another terminal routes to create-fresh instead of putting the operator in front of a picker
holding nothing. Attaching a second client does not give that session a second independent view: both
clients share **one** window, and tmux resizes it to fit the newly-attached client (its default
`window-size latest` — the dev image bakes no tmux config), so the terminal already sitting in the
session gets reflowed under the operator. The filter is **additional to** the state filter, never a
replacement: a stopped in-cwd session counts as 0 whether or not it is attached.

**`kc session attach <name>` is the deliberate escape hatch** for a second client on an
already-attached session (see [attach.md](attach.md)), and is what makes removing the *accidental*
second attach from the automatic path safe. It is non-interactive, runs no Bubble Tea, and gates on
**liveness alone**: its `AttachDeps` carries no attached-set seam at all, so attachment cannot reach
that decision and an already-attached session is attached regardless.

### The New tab — the only launch-folder picker (D104)

Its rows are the env's tracked `CLAUDE.md` folders, fetched `/work`-relative in discovery order from
the localhost `GET /local/sessions/cwds` endpoint (see
[launch-cwd-discovery.md](launch-cwd-discovery.md)) through `localclient.Cwds()`, plus at most one
**target row**. Enter creates a session in the highlighted row's launch cwd, which reaches the
localhost create **instead of** the caller's pwd.

It is the **only** interactive launch-folder step in the surface. Bare `kc session`'s create branch
and `--new` create in the caller's cwd (or `--cwd`) with **no** interactive step at all: those paths
never construct the program and never fetch candidates.

The target row and its highlight answer **two separate questions**:

- **Which folder the tab aims at** (`Deps.folderTarget`) — the resolved `--cwd` when the flag named a
  folder, else the caller's pwd.
- **Whether the resulting row is pre-selected** (`buildFolderEntries`) — keyed on what the target
  *resolves to*, never on whether `--cwd` was passed.

Resolving those separately gives three cases:

- the target **matches a discovered candidate** (compared in display space via `workpath.Display`):
  that candidate is pre-highlighted and **no** target row is appended, so a single Enter launches
  there;
- the target matches nothing and **equals the pwd**: an **unselected** `Current folder (<display>)`
  row is appended, with the cursor on the first discovered candidate;
- the target matches nothing and is **anything else**: a **pre-selected**
  `Requested folder (<display>)` row is appended, because the operator named a folder they are not
  standing in.

The label and the cursor read off the **same** test, so they cannot disagree: a row can never be
pre-selected while claiming to be the current folder, nor sit unselected while claiming to be a
requested one.

The consequence is the point of the rule: **`kc session --ui --cwd .` behaves exactly as no flag at
all** — as does `--cwd` naming the pwd by any other spelling. `--cwd` is deliberately inert when it
names the folder the operator is already standing in, and live precisely when it names one they are
not. (It also stays live outside `/work`: `workpath.Display` returns such a path verbatim, so no
`/work`-relative candidate can match it, and the target row is the only way the flag can reach the
tab.)

A candidate's row sends its own `/work`-relative string, which round-trips through
`ResolveLaunchCwd`'s re-rooting; the target row sends the **absolute** target path, so the recorded
cwd matches future pwd filters (D082). See [../cwd-resolution.md](../cwd-resolution.md).

**The tab is never empty and never hard-fails.** A candidate-fetch error or an empty candidate list
still yields a usable tab, because the builder always offers the target row — with no candidates the
result is exactly that row at cursor 0. A fetch error additionally raises a warning, carried into the
program and printed on the restored terminal.

A program **construction/runtime failure** (a `RunPicker` *error*, not a clean Esc) is likewise not a
dead end: it degrades to a **create in the launch target with a visible stderr warning** (WK-04), and
the carried candidate-fetch warning, if any, is printed alongside it — the program never got to hand
it back in an outcome.

## The `--cwd <path>` flag (WK-05)

`--cwd <path>` is a **local** flag on `kc session` only — not a persistent flag on the parent, and
not registered on `attach`, so `kc session attach --cwd` is cobra's unknown-flag usage error: it
**prints** the error line plus `attach`'s usage block to stderr and exits 2 (never silently — see
[../binary-modes.md](../binary-modes.md#no-rejection-is-ever-silent)).

Its **presence** is detected via `Flags().Changed("cwd")`, not by the value being non-empty, and the
value is read **as given**. `Deps.resolvedLaunchCwd` then makes a **relative** value absolute against
the caller's process working directory before it leaves the CLI, so `kc session --cwd sub` run in
`/work/Repo` launches in `/work/Repo/sub` rather than `/work/sub`. An **absolute** value and the
**empty string** pass through unchanged. The path is **not** validated — no existence check — the
worker's `ResolveLaunchCwd` rule plus its launch-time missing-dir fallback degrade a bad path with a
warning (D091), rather than the CLI bricking. Full rationale for resolving here:
[../cwd-resolution.md](../cwd-resolution.md).

What the flag then does depends on the form:

- on a **create** — bare `kc session` whenever it creates (with or without a TTY) and `--new` — it
  *is* the launch cwd, via `Deps.launchTarget`;
- under **`--ui`** it *aims the New tab* — via `Deps.folderTarget` — and does not skip it. What
  reaches the worker there is always the **picked row's** launch cwd, which is the resolved `--cwd`
  only when the operator picks the target row the flag aimed at.

The `--cwd` help text says exactly this, and is deliberately weaker than "pre-selects it", because
the tab pre-selects the target only where it differs from the folder the operator is standing in.

**`--cwd ""` means two different things on the two paths**, and both are correct:

- on a **create** it is set-but-empty, which `launchTarget` passes through as `""` — the worker-side
  form of "use the env's configured `env.cwd` default". Turning it into the pwd would break that
  contract;
- under **`--ui`** it names no folder the tab can render or match, so `folderTarget` treats it as **no
  target given** and falls back to the pwd — no `--cwd` value reaches the worker at all on that path,
  because the picked row's launch cwd is what travels.

The asymmetry is deliberate; it is stated here rather than left derivable from the two accessors.

## The connect-verb collapse (D172, amending D163)

The surface used to be four verbs over two screen models: bare `kc session`, `session create`,
`session reconnect`, and — after D163 — one alternate-screen program that *routed* between a session
view and a launch-folder view in place. It is now **one verb over one two-tab app**.

D163's alternate screen and its single-program rule stand; what changes is the screen model inside
it. Routing between two views meant a mode: the folder view was reachable only *through* a synthetic
`Start new session` row, it fetched its candidates on the transition (so it had a loading frame to
render), and Esc had to mean two different things depending on which view held it. Two resident tabs
remove all three at the source — both surfaces exist at once, both are resolved before the program
starts, and Esc closes.

The verbs collapsed for the same reason. `create` and `reconnect` were the *always* forms of the two
things bare `kc session` chose between; as flags on the one verb (`--new`, `--ui`) they stop being a
separate command surface with its own flag sets, help pages and usage errors to keep in step. The
retired names are deleted outright — not hidden, not aliased, no deprecated stubs — so they land on
the parent's stray-positional usage error.

Two earlier clauses do not survive this, and what replaced each is stated where it lives:

- **D082's "the picker is cwd-scoped to its pwd" clause.** The Reconnect tab is **cross-folder**, and
  running-only. What remains of D082 is below; the cwd-scoped *list* is gone.
- **D103's `Ctrl+A` all-folders toggle** (itself an amendment to D082). There is no toggle, because
  there is nothing to toggle between: the tab is cross-folder by default, and `Ctrl+A` falls through
  inert with the rest of the unbound keys. D103's transport half — the CLI signals the extension
  rather than attaching — is untouched and is documented above.

## The caller's pwd (D082)

The invocation's process working directory (`Deps.Pwd`, from `os.Getwd`) is used **verbatim** in
three places: the bare path's running-in-cwd routing filter, the Reconnect tab's initial-cursor match
target, and the cwd a new session starts in when no `--cwd` overrides it. An empty `Pwd` is a fatal
precondition for **every** entrypoint.

Both the filter and the cursor match run **client-side**, so neither needs a wire surface; the pwd
reaches the daemon only as the cwd on the localhost `POST`, an internal (non-contract) shape (see
[../api/localhost-subpath.md](../api/localhost-subpath.md)).

Opening a **cross-folder** session needs no special handling on the CLI side: the open-existing route
carries the cwd from the registry, so the session opens in **its own** cwd (and the local-attach
fallback is cwd-agnostic via `tmux attach`).

## Display vs. canonical cwd

The picker **displays** a cwd relative-under-`/work` (stripping the prefix for the common case,
absolute otherwise) — a render-layer transform only (D087, whose operator-facing render rule is
shared with the bot). The recorded/matched cwd is always the canonical absolute path; the display
never changes what is stored or matched (see [../cwd-resolution.md](../cwd-resolution.md)).

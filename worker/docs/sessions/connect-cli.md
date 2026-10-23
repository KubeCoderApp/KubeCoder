# The connect CLI

The `kc` CLI's `session` category gives the operator an in-terminal way to reach sessions. There is
**one** interactive connect verb — bare `kc session`, whose `--new` / `--ui` flags select among its
three forms — beside the non-interactive `kc session attach <name>` (the entrypoint the VS Code
extension's terminals run; see [attach.md](attach.md)) and the read-only [`kc session list`](session-list-cli.md).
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

## The three interactive forms

`--new` and `--ui` are **mutually exclusive** (`MarkFlagsMutuallyExclusive`, so setting both is a
cobra usage error raised *before* `RunE`: the `Error:` line plus the usage block on stderr, exit 2);
neither set is bare `kc session`. `Connect` fails loudly on an **empty pwd first** (D082) — an
unknown pwd would mis-scope the routing count and start a session in the wrong place.

- **`--new`** — create in the launch target, and nothing else: no list call, no picker, no TTY
  requirement of its own (`--attach` still imposes one).
- **`--ui`** — always the two-tab picker, opening on **New** whatever the session counts, reusing
  nothing automatically. Without a terminal it is a **loud non-zero error**, not a silent fallback,
  because the operator asked for the UI by name: one stderr line naming the two ways forward —
  `kc session` and `kc session --new` — and exit 1. It deliberately does **not** name
  `kc session attach <name>`: that mode refuses without a terminal too, so a caller reading this line
  has nowhere to run it either.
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

It gates the **three** things in this surface that need a terminal, and in every case as a
*pre*-check:

- every path that would construct the **Bubble Tea program**, so the program is never constructed
  without a terminal;
- every path that would exec the **tmux attach**, so `--attach` refuses and the auto fallback prints
  instead — the seam replaces the process image, so this one could not be error handling even if it
  wanted to be (see [open-transport.md](open-transport.md));
- **`kc session attach <name>`**, which refuses on the same reasoning through its own `IsTTY` seam
  (see [attach.md](attach.md)).

Without a TTY, bare `kc session` **creates a fresh session in the caller's cwd** (or `--cwd`),
consulting nothing — whatever running unattached sessions sit there. Bare and `--new` are
indistinguishable without a terminal, and `runningInCwd` is consulted only on the TTY path.

**Why no reuse without a terminal.** A reuse the caller cannot see is worse than a create: bare
`kc session` must never silently attach a script to a session it did not name. Collapsing the two
forms onto one behaviour is the operator's ruling, and two consequences ride with it, both accepted:

- a script calling bare `kc session` **in a loop accumulates sessions**;
- reaching a *specific* existing session by name means **`kc session attach <name>`** — which is the
  non-interactive way in the sense that it runs no picker, but still needs a terminal of its own, so
  a caller with none has no way to reach an existing session at all.

**What that create reports.** It exits **0**, on the CLI's own message. With nothing that would open
the signal and no terminal to fall back into, it prints one line naming the created
session and the command that reaches it (`kc session attach <name>`, from a terminal). It
deliberately does **not** reuse `--no-attach`'s line: that one advises re-running `kc session`, which
is sound for an operator who declined the attach and would loop a caller with no terminal straight
back to where it started. Like `--no-attach`'s, this line branches on whether `kc` sent a window id
(see [open-transport.md](open-transport.md)); the `kc session attach` remedy is the same
either way. `--attach` in the same no-terminal setup **refuses** instead (below).

## The two-tab picker

The picker is **one alternate-screen Bubble Tea + Lipgloss program** (`tabApp`) holding **both tabs
resident**: **New**, the launch-folder rows a session is created in, and **Reconnect**, the
cross-folder rows an existing session is opened from. The library owns raw mode, key and mouse
decoding, in-place repaint, resize, and terminal cleanup, rather than hand-rolling them (which
produced bugs).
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

How the program paints itself — the tab bar, the full keymap and the frame budget that decides how
many rows a short terminal shows: [picker-frame.md](picker-frame.md). What the mouse does on that
frame, and the geometry that resolves a pointer position to a row: [picker-mouse.md](picker-mouse.md).

**The program decides; the caller acts.** It returns an *outcome* — open this session, create in this
cwd, cancel — and every effect that outcome implies runs after the program has quit and restored the
terminal (`applyOutcome`): the localhost create / open-existing calls, the `tmux attach` exec (which
replaces the process image, so it must land on a clean tty outside the alternate screen), and every
stderr write. A warning raised **before** the program travels through it in the outcome and is
printed afterwards; writing to stderr into a live frame would corrupt it.

Every external effect is an injectable seam (`Deps`) — the localhost client, the program runner, the
writers, the tmux-attach exec, the TTY detector, and the attached-session query — so the
routing/keymap/empty-list/Esc/no-TTY logic is fully unit-tested without a real terminal, tmux, or
network. Alt-screen entry and mouse reporting both ride the model's own view rather than a program
option, so no seam can hide either: the sandbox asserts them at model level — every frame is an
alternate-screen view with all-motion mouse reporting on — and as the actual enable/restore escape
pairs the real event loop emits.

### The Reconnect tab

Its rows are the tracked sessions across **every** folder — there is no per-folder scoping toggle —
restricted to sessions that are **running**, **not already client-attached** and **not headless**,
re-sorted most-recently-active first so the order never depends on the caller. It appends no
synthetic row: an empty result is genuinely empty.

A row's **first line is the session's `title`** — the worker-derived display label on the wire view
([session-title.md](session-title.md)), rendered verbatim. The field is required and never empty
(the worker substitutes the session's name itself when the transcript yields nothing), so the tab
applies no fallback of its own.

**Stopped sessions are therefore not pickable at all**, and that is the deliberate consequence, not
an oversight. A pick can only ever route into an **open**, and nothing on that path revives a dead
session: the open-existing route is **signal-only** and creates nothing (D103), and the terminal it
opens runs `kc session attach`, which never creates either (see [attach.md](attach.md)) — so a
stopped pick would resolve to an open against dead tmux. Stopped sessions remain visible in
[`kc session list`](session-list-cli.md), which filters nothing.

**Hiding already-attached sessions (WK-01).** Reconnecting to a session that already has a client
attached from another terminal is not useful, so the tab hides it. Attachment is a **tmux-local**
determination — the CLI runs in the dev container beside the tmux server that hosts the sessions —
read through a `Deps` seam that production wires to the daemon's own query, `session.AttachedTmuxSessions`
([registry-and-tmux.md](registry-and-tmux.md)); `SessionView` gains no field and no wire contract
changes. A tmux-query error degrades to an **empty set** (show all): the goal is to hide attached
sessions, so on doubt they are shown, never hidden.

**The bare path applies the same filter**, so a lone running in-cwd session that is already
open in another terminal routes to create-fresh instead of putting the operator in front of a picker
holding nothing. Attaching a second client does not give that session a second independent view: both
clients share **one** window, and tmux resizes it to fit the newly-attached client (its default
`window-size latest`, which KubeCoder ships nothing to override), so the terminal already sitting
in the session gets reflowed under the operator. The filter is **additional to** the state filter, never a
replacement: a stopped in-cwd session counts as 0 whether or not it is attached.

**`kc session attach <name>` is the deliberate escape hatch** for a second client on an
already-attached session (see [attach.md](attach.md)), and is what makes removing the *accidental*
second attach from the automatic path safe. It runs no Bubble Tea, and **attachment is not among the
things it gates on**: its `AttachDeps` carries no attached-set seam at all, so an already-attached
session is attached regardless — what it does check is liveness and a terminal.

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

The flag's own resolution rules are in [cwd-flag.md](cwd-flag.md).

**The folders the tab lists** are the discovered candidates, preceded by the env's configured launch
folder — the response's `configuredCwd`, where a cwd-less start lands — whenever discovery did not
list it (`withConfiguredCwd`). Discovery offers only tracked-`CLAUDE.md` folders, so the primary repo
can be missing from it; the tab offers it all the same, as an ordinary row, which is the rule
vscode-desktop's launch-folder picker applies too. Both strings come from one response in one display
form, so membership is a plain string match and the folder is never listed twice; and because the
cases below match the target against the whole list, a configured folder that is also the target is
pre-highlighted rather than repeated as a target row. A failed fetch carries no configured folder and
adds nothing.

Resolving those separately gives three cases:

- the target **matches a listed folder** (compared in display space via `workpath.Display`):
  that candidate is pre-highlighted and **no** target row is appended, so a single Enter launches
  there;
- the target matches nothing and **equals the pwd**: an **unselected** `Current folder (<display>)`
  row is appended, with the cursor on the first listed folder;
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

**`--omit-current-folder` drops exactly the row it is named after** — the appended row in its
`Current folder (…)` form, the second of the three cases above. The first has no appended row to drop
and the third keeps its `Requested folder (…)` row, so the flag never takes away a folder the operator
asked for; and because it reads that same resolution test, `--cwd .` is suppressed *by* the invariant
above rather than in spite of it. It is a plain bool local to `kc session` (never on `attach`), read
by value with no `Changed()` probe, carrying **no** mutual exclusion with `--cwd` or anything else,
and it reaches every path that builds the tab — `--ui` and bare-on-a-TTY alike.

A candidate's row sends its own `/work`-relative string, which round-trips through
`ResolveLaunchCwd`'s re-rooting; the target row sends the **absolute** target path, so the recorded
cwd matches future pwd filters (D082). See [../cwd-resolution.md](../cwd-resolution.md).

**The tab never hard-fails.** A candidate-fetch error still yields a usable tab, because the builder
offers the target row — with no folders to list the result is exactly that row at cursor 0. A fetch error additionally raises a warning, carried into the program and printed on the
restored terminal.

**`--omit-current-folder` is the one input that can leave the tab with no rows at all**, and only
when the candidate fetch failed — an empty discovery still lists the configured folder: there the row
it drops would have been the tab's only one. That is not a case to guard against — the flag is honoured unconditionally, with no
last-row-survives branch and no startup usage error, so its effect never depends on the rest of the
list. Enter on the resulting tab is inert like Enter on any empty list, and what the tab paints in
place of the rows is [picker-frame.md](picker-frame.md)'s. The Reconnect tab is untouched by the flag.

A program **construction/runtime failure** (a `RunPicker` *error*, not a clean Esc) is likewise not a
dead end: it degrades to a **create in the launch target with a visible stderr warning** (WK-04), and
the carried candidate-fetch warning, if any, is printed alongside it — the program never got to hand
it back in an outcome.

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

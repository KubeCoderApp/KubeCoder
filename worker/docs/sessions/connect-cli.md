# The connect CLI

The `kc` CLI's `session` category gives the operator an in-terminal way to reach sessions. Bare
`kc session` runs a **smart default**; `kc session create` always starts a fresh session;
`kc session reconnect` always opens the interactive picker. All three are short-lived foreground
HTTP clients of the localhost sub-path; they add no worker→controller surface (D002).
`internal/sessioncli` holds the decision logic. (`kc session attach <name>` is the separate
non-interactive entrypoint the VS Code extension's terminals run — see
[attach.md](attach.md) — and is unchanged.)

`kc session list` prints the sessions rather than opening one (below).

The **headless-drive** verbs (`create-headless`/`send`/`interrupt`/`status`/`end`) live under the
same `kc session` category but drive the programmatic engine, not tmux — see
[headless-cli.md](headless-cli.md). This doc covers only the tmux/attach connect verbs.

**Headless sessions are excluded from the reconnect/attach picker.** A headless session has no tmux
to attach, so it is never a reconnect/open target: every entry whose `mode` is `headless` is filtered
out of **all four** in-worker views of the list — the smart default's running-in-cwd routing, the
cwd-scoped picker list, the Ctrl+A all-folders list, and the no-TTY print list (`isHeadless`, a
client-side filter — the entry still appears on the unified wire list with its mode, and no wire
contract changes).

The localhost list the picker reads is **itself unified across both kinds**
([../api/localhost-subpath.md](../api/localhost-subpath.md)), so this filter is what keeps the picker
interactive-only — it does real work on every view, not belt-and-suspenders. When it empties a view
(a cwd whose only sessions are headless), the view falls through to the `["Exit","Start new session"]`
fallback, exactly as the attached-set filter does — never a dead end.

## `kc session list` — the one cross-kind connect-side verb

`kc session list` is **read-only**: it lists, and never creates, attaches, or opens anything. It is
the one `kc session` connect-side verb that deliberately **shows** headless sessions. The picker and
the smart default filter them out (above) because a headless session has no tmux to attach — but a
*list* that hid them would hide exactly the sessions `create-headless`/`send`/`status`/`end` operate
on. Every row therefore carries its **`mode`** (`interactive` | `headless`) as a column, beside the
name, state (`running` | `stopped`), directory, relative last activity, and the best-effort summary
where one exists. A row's state column is the list view's own `state`: a `SessionView` carries no
`attached` field, so the list never renders `kc session status`'s `Connected` / `Not connected` line.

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

## Smart default, selection, and transport (D103)

Two **orthogonal** axes — the flags override a smart default:

- **Selection — which session.** Bare `kc session` resolves by the **running, not-already-attached**
  sessions in the calling cwd: **0** → create a fresh session; **exactly 1** → open that one (no
  one-item picker); **≥2** → the reconnect picker. A lone **stopped** in-cwd session counts as **0** →
  create fresh (the automatic decision never auto-opens a dead session), and so does a lone **running**
  one that already has a client attached (see [hiding already-attached sessions](#the-interactive-picker)
  below). `session create` always creates; `session reconnect` always shows the picker (cwd-scoped,
  possibly empty). The picker's `buildEntries` still lists **all** cwd sessions regardless of state;
  only the bare-`session` automatic decision keys on *running*.
- **Transport — where it opens.** By default the CLI **signals** the extension rather than attaching
  in the calling terminal: on create it emits the open-session signal (via the localhost create
  route), on picking an existing session it hits `POST /local/sessions/{name}/open` (see
  [../api/localhost-subpath.md](../api/localhost-subpath.md)). If the signal is **deliverable** (a
  subscriber is connected) it prints a short confirmation (`Opening session "<name>" in VS Code…`)
  and exits 0 without attaching; if **not** deliverable it falls back to attaching in the calling
  terminal exactly as before (a bare pod shell with no extension still works).
  - `--attach` forces an in-place attach **and** suppresses the emit entirely (no double-open),
    regardless of subscriber, with no confirmation.
  - `--no-attach` still emits but **never** falls back to an in-place attach: deliverable → the
    confirmation; no subscriber → a **distinct honest line** telling the operator to re-run
    `kc session` (never the false "Opening…" line, never silent).
  - `--attach` and `--no-attach` are **mutually exclusive** (setting both is a cobra usage error: it
    prints the `Error: …` line plus the command's usage block to stderr and exits 2). They apply to
    bare `session`, `session create`, and `session reconnect`; `session attach` carries neither.

## The interactive picker

The picker is built on **Bubble Tea + Lipgloss** (D072): the library owns raw mode, key decoding,
in-place repaint, resize, and terminal cleanup, rather than hand-rolling them (which produced bugs).
Every external effect is an injectable seam — the localhost client, the program runner, the writers,
the tmux-attach exec, a TTY detector, and an attached-session query — so the ordering/keymap/
empty-list/Esc/no-TTY logic is fully unit-tested without a real terminal, tmux, or network. Entries
render two lines (the best-effort summary or name, plus cwd and relative last-activity),
most-recently-active first, with synthetic `Start new session` / `Exit` rows. Each rendered frame is
padded with a blank line at the top and bottom for breathing room.

**TTY detection is a real-terminal check.** The picker's `isTTY` seam uses `term.IsTerminal`, not the
`os.ModeCharDevice` idiom, so a character device that is not a terminal — notably `/dev/null` — reports
**non-interactive** and never launches the Bubble Tea program (WK-03). `kc session create </dev/null`
therefore creates in the pwd (its no-TTY fallback), and `kc session reconnect </dev/null` prints the
cwd-scoped list and exits 1 (the no-TTY branch); neither dead-ends. A real terminal and a genuine
pipe/file redirect keep their existing classification.

**Hiding already-attached sessions (WK-01).** Reconnecting to a session that already has a client
attached from another terminal is not useful, so the reconnect picker **hides** it. Attachment is a
**tmux-local** determination — the CLI runs in the dev container beside the tmux server that hosts the
sessions — read through a `Deps` seam (production runs `tmux list-clients -F '#{client_session}'`;
`SessionView` gains no field and no wire contract changes). The attached-set is computed **once** at
`reconnect` entry and applied to **every** view: the cwd-scoped list, the Ctrl+A all-folders list, and
the no-TTY print list. A session hidden in the cwd view never reappears when Ctrl+A expands to all
folders. A tmux-query error degrades to an **empty set** (show all) — the goal is to hide attached
sessions, so on doubt they are shown, never hidden — and when filtering empties a view it falls through
to the `["Exit","Start new session"]` fallback (no dead-end).

**The smart default applies the same filter (#139).** Its running-in-cwd routing keys on state + cwd
**+ attachment**, so a lone running in-cwd session that is already open in another terminal routes to
**create-fresh** instead of being auto-opened. Attaching a second client does not give that session a
second independent view: both clients share **one** window, and tmux resizes it to fit the
newly-attached client (its default `window-size latest` — the dev image bakes no tmux config), so the
terminal already sitting in the session gets reflowed under the operator. This is **one predicate with
no special case** — 0 unattached → create fresh; exactly 1 → open it; ≥2 → the picker — so when
*every* running in-cwd session is attached the filtered count is **0** and the smart default creates
fresh. That is what the picker would have offered anyway (with no unattached sessions it holds only
`Exit` / `Start new session`), which is why the arm needs no special-casing. The filter is
**additional to** the state filter, never a replacement: a stopped in-cwd session still counts as 0
whether or not it is attached.

Each entrypoint reads the attached-set seam **once per invocation** and threads it down — `Reconnect`
at entry, the smart default before its routing predicate — so the smart default's ≥2 arm reaches the
picker without a second tmux query.

**`kc session attach <name>` is the deliberate escape hatch** for a second client on an
already-attached session (see [attach.md](attach.md)), and is what makes removing the *accidental*
second attach from the smart default safe. It is non-interactive, runs no Bubble Tea, and gates on
**liveness alone**: its `AttachDeps` carries no attached-set seam at all, so attachment cannot reach
that decision and an already-attached session is attached regardless.

## The launch-folder picker on the create paths (D104)

Every path that **creates** a new session — the bare-`session` `0 → create` branch, `session create`,
and the reconnect picker's "Start new session" — funnels through one place (`createSession`), so they
all front the create with a **launch-folder picker** before the localhost create. It is a separate,
single-line Bubble Tea model (no Ctrl+A, no two-line metadata) reusing the picker's `styleSet`/chevron
render; its footer surfaces the cancel key (`esc · cancel`). The candidates are the env's tracked
`CLAUDE.md` folders, fetched `/work`-relative in discovery order from the localhost
`GET /local/sessions/cwds` endpoint (the same list slice 049 serves; see
[launch-cwd-discovery.md](launch-cwd-discovery.md)) through `localclient.Cwds()`. The chosen folder's
launch cwd reaches the create **instead of** the verbatim pwd.

- **Pre-highlight the current folder.** When `workpath.Display(pwd)` equals a candidate string, that
  candidate is pre-selected, so a single Enter launches in the folder the operator is standing in. The
  match is a pure display-space string compare — render-only, never a launch/match form.
- **The "Current folder" entry.** When the calling cwd is **not** a candidate, an unhighlighted
  `Current folder (<cwd>)` row is appended (label `/work`-relative via `workpath.Display`, launch
  target the **absolute** pwd), with the cursor on the first discovered candidate, not this row. There
  is no synthetic `/work`/`default` entry.
- **Fallbacks, never a dead end.** No candidates → create in the pwd directly (no picker). A
  candidate-fetch error → create in the pwd with a **visible stderr warning** (never hard-fail). No TTY
  → skip the picker and create in the pwd (a non-interactive create still works — distinct from the
  reconnect picker's print-and-exit-1). A clean Esc/Ctrl+C **cancels** the create: exit 0, no session
  started. A picker **construction/runtime failure** (a `RunPicker` *error*, not a clean Esc) is not a
  cancel — it **degrades to a pwd-create with a visible stderr warning** in both pickers (WK-04): the
  launch-folder picker returns the pwd, and the reconnect picker degrades through the create funnel
  (`createSession`). This keeps a broken TTY/cancelreader from dead-ending the operator.

## The `--cwd <path>` flag (WK-05)

`--cwd <path>` forces the launch cwd to `<path>` and **skips the folder picker entirely**, for **every**
create in that invocation (it threads through the create funnel, including the reconnect picker's "Start
new session"). The path is **not** validated by the CLI — sent verbatim; the worker's single
`ResolveLaunchCwd` rule plus its launch-time missing-dir fallback degrade a bad path with a warning
(D091), rather than the CLI bricking. It is a **local** flag on bare `kc session` and `kc session
create` only — not a persistent flag on the `session` parent, and not on `reconnect`/`attach`, so
`kc session reconnect --cwd` is cobra's unknown-flag usage error: it **prints** `Error: unknown flag:
--cwd` plus `reconnect`'s usage block to stderr and exits 2 (never silently — see
[../binary-modes.md](../binary-modes.md#no-rejection-is-ever-silent)). Presence is detected via
`Flags().Changed("cwd")`, so `--cwd ""` is honoured (forces `""` → the env.cwd default) and an absent
flag means "show the picker". On the 1-running bare-`session` path no create happens, so `--cwd` is inert
there — it applies only to a create.

## cwd scoping (D082, amended by D103)

The mode's process working directory (`Pwd`, from `os.Getwd`) is used **verbatim** both as the
picker's cwd filter and as the cwd a new session starts in. Filtering is client-side, so scoping the
picker to its own pwd keeps the change worker-side; the localhost `POST` carries that pwd as an
internal (non-contract) shape (see [../api/localhost-subpath.md](../api/localhost-subpath.md)). An
empty `Pwd` is a fatal precondition for **every** entrypoint — including the smart default, which
must never mis-scope its running-in-cwd count.

The picker is cwd-scoped **by default**, but **Ctrl+A** toggles it to the live sessions across **all**
folders (amending D082's pwd-scoped-picker clause, D103). Selecting a cross-folder session reconnects
to it and opens in **that session's own cwd** — the open-existing route carries the cwd from the
registry, so a cross-folder pick needs no special handling on the CLI side (and the local-attach
fallback is cwd-agnostic via `tmux attach`).

## Display vs. canonical cwd

The picker **displays** a cwd relative-under-`/work` (stripping the prefix for the common case, absolute
otherwise) — a render-layer transform only (D087, whose operator-facing render rule is shared with the
bot). The recorded/matched cwd is always the canonical absolute path; the display never changes what is
stored or matched (see [../cwd-resolution.md](../cwd-resolution.md)).

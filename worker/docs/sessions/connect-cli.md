# The connect CLI

The `kc` CLI's `session` category gives the operator an in-terminal way to reach sessions. Bare
`kc session` runs a **smart default**; `kc session create` always starts a fresh session;
`kc session reconnect` always opens the interactive picker. All three are short-lived foreground
HTTP clients of the localhost sub-path; they add no worker→controller surface (D002).
`internal/sessioncli` holds the decision logic. (`kc session attach <name>` is the separate
non-interactive entrypoint the VS Code extension's terminals run — see
[attach.md](attach.md) — and is unchanged.)

## Smart default, selection, and transport (D103)

Two **orthogonal** axes — the flags override a smart default:

- **Selection — which session.** Bare `kc session` resolves by the **running** sessions in the
  calling cwd: **0** → create a fresh session; **exactly 1** → open that one (no one-item picker);
  **≥2** → the reconnect picker. A lone **stopped** in-cwd session counts as **0** → create fresh
  (the automatic decision never auto-opens a dead session). `session create` always creates;
  `session reconnect` always shows the picker (cwd-scoped, possibly empty). The picker's
  `buildEntries` still lists **all** cwd sessions regardless of state; only the bare-`session`
  automatic decision keys on *running*.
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
  - `--attach` and `--no-attach` are **mutually exclusive** (a usage error if both). They apply to
    bare `session`, `session create`, and `session reconnect`; `session attach` carries neither.

## The interactive picker

The picker is built on **Bubble Tea + Lipgloss** (D072): the library owns raw mode, key decoding,
in-place repaint, resize, and terminal cleanup, rather than hand-rolling them (which produced bugs).
Every external effect is an injectable seam — the localhost client, the program runner, the writers,
the tmux-attach exec, and a TTY detector — so the ordering/keymap/empty-list/Esc/no-TTY logic is fully
unit-tested without a real terminal, tmux, or network. Entries render two lines (the best-effort
summary or name, plus cwd and relative last-activity), most-recently-active first, with synthetic
`Start new session` / `Exit` rows. Both `pickerModel.View` and the launch-folder `folderModel.View`
render with a blank line above and below the frame (WK-05/#120).

The TTY detector (`isTTY`, `internal/sessioncli/seams.go`) is a REAL terminal check
(`term.IsTerminal(int(os.Stdin.Fd()))`, mirroring `internal/cexec`'s `detectTerm`) — not the older
`os.ModeCharDevice` idiom, which misclassified `/dev/null` (a character device, but not a terminal)
as interactive. `kc session create </dev/null` (and `reconnect </dev/null`) now correctly takes the
no-TTY fallback instead of constructing (and crashing) a Bubble Tea program; a real terminal and a
genuine pipe/regular-file redirect keep their existing classification.

**Reconnecting hides already-attached sessions (WK-01/#98).** Reconnecting to a session that already
has a tmux client attached from another terminal is not useful, so `reconnectPicker` queries the
local tmux server ONCE per invocation (`Deps.AttachedSessions`, a new seam wired to a real
`tmux list-clients -F "#{client_session}"` query in production — one bare session name per attached
client; tmux does not preserve a literal tab in `-F` output, which is why this bare-name
`list-clients` query is used instead of a tab-separated `list-sessions` one) and filters that
set out of the list before building ANY of the three views it produces: the default cwd-scoped view,
the Ctrl+A all-folders view (rebuilt in-model from the SAME filtered basis, `pickerModel.resp`), and
the no-TTY print list. A query error fails **open** (shows every session, hides none) rather than
shrinking or emptying the picker; filtering out every session falls through to the existing
no-candidates `[Exit, Start new session]` pair, Exit pre-selected — never a dead end. `SmartSession`'s
`runningInCwd` counter and its exactly-1-running auto-open branch are untouched by this filter (they
run before `reconnectPicker` is ever called).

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
  reconnect picker's print-and-exit-1). Esc/Ctrl+C **cancels** the create: exit 0, no session started.
  A `RunPicker` construction/runtime failure (the cancelreader/epoll class) is **NOT** treated as a
  cancel (WK-04/#103): it degrades to a pwd-create — `Client.Start` runs with the pwd, exit 0, with a
  distinct visible stderr warning — the same "never dead-end" outcome as the other fallbacks above.
  This is the create/folder picker ONLY: the reconnect picker's own `RunPicker` failure is unchanged —
  it still prints `"picker error:"` and exits 1 (an honest non-zero surface, not a silent dead end; a
  reconnect silently becoming a fresh create would be surprising).

## The `--cwd <path>` flag (WK-05)

`--cwd <path>` forces the launch cwd to `<path>` and **skips the folder picker entirely**, for **every**
create in that invocation (it threads through the create funnel, including the reconnect picker's "Start
new session"). The path is **not** validated by the CLI — sent verbatim; the worker's single
`ResolveLaunchCwd` rule plus its launch-time missing-dir fallback degrade a bad path with a warning
(D091), rather than the CLI bricking. It is a **local** flag on bare `kc session` and `kc session
create` only — not a persistent flag on the `session` parent, and not on `reconnect`/`attach`, so
`kc session reconnect --cwd` is cobra's unknown-flag usage error (exit 2). Presence is detected via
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

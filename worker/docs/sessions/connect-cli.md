# The connect CLI

The worker-binary `session` category gives the operator an in-terminal way to reach sessions. Bare
`worker session` runs a **smart default**; `worker session create` always starts a fresh session;
`worker session reconnect` always opens the interactive picker. All three are short-lived foreground
HTTP clients of the localhost sub-path; they add no worker→controller surface (D002).
`internal/sessioncli` holds the decision logic. (`worker session attach <name>` is the separate
non-interactive entrypoint the VS Code extension's terminals run — see
[attach.md](attach.md) — and is unchanged.)

## Smart default, selection, and transport (D103)

Two **orthogonal** axes — the flags override a smart default:

- **Selection — which session.** Bare `worker session` resolves by the **running** sessions in the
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
    `worker session` (never the false "Opening…" line, never silent).
  - `--attach` and `--no-attach` are **mutually exclusive** (a usage error if both). They apply to
    bare `session`, `session create`, and `session reconnect`; `session attach` carries neither.

## The interactive picker

The picker is built on **Bubble Tea + Lipgloss** (D072): the library owns raw mode, key decoding,
in-place repaint, resize, and terminal cleanup, rather than hand-rolling them (which produced bugs).
Every external effect is an injectable seam — the localhost client, the program runner, the writers,
the tmux-attach exec, and a TTY detector — so the ordering/keymap/empty-list/Esc/no-TTY logic is fully
unit-tested without a real terminal, tmux, or network. Entries render two lines (the best-effort
summary or name, plus cwd and relative last-activity), most-recently-active first, with synthetic
`Start new session` / `Exit` rows.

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

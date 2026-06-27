# The connect CLI

Two worker-binary `session` subcommands give the operator an in-terminal way to reach sessions:
`worker session reconnect` (an interactive picker, also the bare `worker session` default) and
`worker session create` (start-and-attach). Both are short-lived foreground HTTP clients of the
localhost sub-path that then `exec tmux attach` — they add no worker→controller surface (D002).
`internal/sessioncli` holds the decision logic.

## The interactive picker

The picker is built on **Bubble Tea + Lipgloss** (D072): the library owns raw mode, key decoding,
in-place repaint, resize, and terminal cleanup, rather than hand-rolling them (which produced bugs).
Every external effect is an injectable seam — the localhost client, the program runner, the writers,
the tmux-attach exec, and a TTY detector — so the ordering/keymap/empty-list/Esc/no-TTY logic is fully
unit-tested without a real terminal, tmux, or network. Entries render two lines (the best-effort
summary or name, plus cwd and relative last-activity), most-recently-active first, with synthetic
`Start new session` / `Exit` rows.

## cwd scoping (D082)

The mode's process working directory (`Pwd`, from `os.Getwd`) is used **verbatim** both as the
picker's cwd filter and as the cwd a new session starts in. Filtering is client-side, so scoping the
picker to its own pwd keeps the change worker-side; the localhost `POST` carries that pwd as an
internal (non-contract) shape (see [../api/localhost-subpath.md](../api/localhost-subpath.md)). An
empty `Pwd` is a fatal precondition for both modes.

## Display vs. canonical cwd

The picker **displays** a cwd relative-under-`/work` (stripping the prefix for the common case, absolute
otherwise) — a render-layer transform only (D087, whose operator-facing render rule is shared with the
bot). The recorded/matched cwd is always the canonical absolute path; the display never changes what is
stored or matched (see [../cwd-resolution.md](../cwd-resolution.md)).

# `kc session list`

The one cross-kind, read-only verb on the connect side: it lists, and never creates, attaches or
opens anything. The interactive connect surface is [connect-cli.md](connect-cli.md).

`kc session list` is **read-only**: it lists, and never creates, attaches, or opens anything. It is
the one `kc session` connect-side verb that deliberately **shows** headless sessions. The connect
paths filter them out (above) because a headless session has no tmux to attach — but a *list* that
hid them would hide exactly the sessions `create-headless`/`send`/`status`/`end` operate on. Every
row therefore carries its **`mode`** (`interactive` | `headless`) as a column, beside the name, state
(`running` | `stopped`), directory, relative last activity, and the session's **title** — the
worker-derived display label ([session-title.md](session-title.md)), required and never empty on the
wire, rendered verbatim with no client-side fallback. A row's state column is the list view's own
`state`: a `SessionView` carries no `attached` field, so the list never renders `kc session
status`'s `Connected` / `Not connected` line.

`List` applies **no** filter of its own — no state filter, no attachment filter, no mode filter — so
it is also the only connect-side verb through which a **stopped** session is visible at all (see
[the Reconnect tab](connect-cli.md#the-reconnect-tab)).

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

The column vocabulary (Session / Mode / State / Directory / Last activity / Title) matches
`kc session status`'s field labels, and the directory and last-activity cells render through the
same shared helpers the picker uses (`displayCwd`'s relative-under-`/work` form, D087; the
relative-age humanizer). The title is the **trailing** column and is never measured or padded — it
is free text, so trailing it unpadded (the `kc project list` description convention) is what keeps a
long title from breaking the alignment of every other column. Rows are rendered in the order the
daemon returned them — the localhost list is already merged across both kinds and sorted
**most-recently-active first** (`drive.Coordinator.ListLocal`), so the CLI does not re-sort.

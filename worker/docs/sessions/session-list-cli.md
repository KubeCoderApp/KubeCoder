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
relative-age humanizer). The title is the **trailing**, unmeasured free-text column
([../cli-output.md](../cli-output.md)). Rows are rendered in the order the daemon returned them —
the localhost list is already merged across both kinds and sorted **most-recently-active first** (`drive.Coordinator.ListLocal`), so the CLI does
not re-sort.

## Cutting the title to the terminal

The wire declares the title a plain string with **no `maxLength`**, and the
[derivation](session-title.md) bounds only the one level of its chain that normalizes a prompt — so an
arbitrarily long title reaches the render, wraps the row, and costs the reader the alignment the other
columns just bought. On a terminal it is therefore **cut** (D254) so the row ends on the terminal's
last column: as much of the title as fits, then `…` and one space. That is the render's only line
keeping trailing whitespace; every other is right-trimmed, so no padding ever trails the last column.

**Two conditions leave the title verbatim**, and the second is the interesting one:

- The title **already fits** the columns left over. Nothing is cut that did not have to be.
- **Fewer than 20 columns are left over** for it. Below that floor the row is allowed to overflow the
  terminal instead, because a title stubbed to a handful of columns names no session — an overflowing
  row is the better failure. This is also what covers every writer that is not a terminal at all: with
  no usable width the leftover is negative, so a pipe, a redirect and a capture buffer print every
  title in full.

The cut is measured in **runes**, the same measure the columns beside it are padded by. No row is ever
dropped and no other cell is ever shortened, and `--output=json` is untouched — its `title` is always
the whole wire value, which is the reason a script reads that rather than the columns.

The width is the real terminal's, read **once at construction** (`NewListDeps` → `term.GetSize` on
stdout): there is **no resize handling**, and the renderer never reaches for a terminal itself. It
arrives as the `ListDeps.Width` seam, whose zero value is the "no usable width" signal, so every
layout above is unit-testable with fakes.

# `kc` output conventions

The conventions every `kc` verb that prints for a human follows: how the caller selects the format,
how the hand-rolled column layouts measure width, and how text KubeCoder does not own is folded to
fit. What each verb actually prints lives with that verb
([sessions/session-list-cli.md](sessions/session-list-cli.md),
[project-introspection.md](project-introspection.md), [env-describe.md](env-describe.md),
[project.md](project.md)).

## `--output` and its accepted set (D194)

Five commands carry the flag — `kc session list`, `kc session status`, `kc env describe`,
`kc catalog`, `kc project list`. Each registers the same help string (`output format: human
(default) or json`) and routes the value through one shared validator, so the accepted set cannot
drift per verb.

That set is exactly **`human`**, **`json`**, and **the flag absent** — an explicitly empty
`--output=` included. `json` is the only value that changes anything: `human` and the absent flag are
the same human render. The validator switches on the **value** alone and no carrier consults
`Flags().Changed("output")` — which is what makes an explicitly empty value accepted where `yaml` is
rejected. That asymmetry is deliberate: an empty string is not a plausible typo.

Any other value is the command's **own** usage rejection: `kc session list --output=yaml` prints
`invalid --output "yaml": want one of human|json` on stderr and exits **2**, with no usage block
([cli-exit-codes.md](cli-exit-codes.md)). It is raised first thing in the `RunE`, before the verb's
`Deps` are built, so nothing is dialled and no manifest is read on the way to the rejection. The flag's help text names the two values verbatim for
the same reason the validator exists: help that offered a value the validator rejects would be worse
than no help.

The same argument puts the two values on the **completion** path: every carrier registers a candidate
function built from those same constants, so what TAB offers cannot drift from what the validator
takes ([cli-tree.md](cli-tree.md#shell-completion-d195)).

A sixth carrier joins the convention or fails the build. A test walks the built tree and flags every
**runnable** command whose **effective** flag set carries `--output` — local, own-persistent, and
parent-persistent registrations alike — then fails if one of them is missing from the table that
pins the accepted set and the rejection. A second sweep over that same set fails a carrier that
registers the flag but no completion for it. A non-runnable category parent is not a carrier: it has
no `RunE` to thread a value through, so an inherited `--output` is its children's business. A
runnable one is a carrier even when its `RunE` only renders help, because it still accepts the
value.

## Hand-rolled column widths are rune counts

`kc session list`, `kc project list`, `kc project info` and `kc catalog` each lay their human output
out as aligned columns computed on the spot: one pass over the cells for the widest in each
**measured** column, then `%-*s` per cell. Every one of those width passes counts **runes**
(`utf8.RuneCountInString`), which is what `fmt` pads `%-*s` by — so a column is exactly as wide as its
widest cell, whatever bytes those runes take.

`kc project`'s status line is the same rule against a different target: it hand-rolls its padding to
put the `[  OK  ]` marker at a terminal **column** count ([project.md](project.md)), and measures
both its prefix — which carries the statement, straight out of the operator's
`.kubecoder/project.yaml` — and its tag in runes for that reason.

Rune count, not display width: an East-Asian wide character or a combining mark counts as one
column, and the module carries no rune-width dependency. No column layout shares a helper — the
convention **is** the stdlib call, written at each site; a sixth column site writes the same
one-liner.

**A free-text column is never measured and never padded** — `kc session list`'s title,
`kc project list`'s and `kc catalog`'s description — so one over-long value cannot widen that column on
every row. What bounds it instead is each verb's own business, and the three answer differently:
`kc session list` **cuts** its title where there is a terminal width to cut at
([sessions/session-list-cli.md](sessions/session-list-cli.md)), `kc catalog` **folds** its description
at the fixed width below, and `kc project list` bounds its description by neither — a long one simply
runs past the other rows' ends.

## Operator-authored text folds at 80 columns

Two verbs print free text KubeCoder does not own: `kc env describe`'s instruction blurbs — the
env-level one and each per-tool section ([env-describe.md](env-describe.md)) — and `kc catalog`'s
entry descriptions. Both fold it through one shared leaf package, `internal/clitext`.

The width is a **fixed policy, not a measurement** (D253). The fold consults no terminal and no environment,
so the text reads the same however wide the window is and whether or not the writer is a terminal —
which is what lets whoever authors a blurb predict what a pod will print.

Only a source line **wider than 80** folds; one that already fits comes back **byte-identical**, so
text wrapped by hand at the source renders as authored. The 80 is measured over the source line
**alone**, exclusive of the indent the caller prints it under, in the same runes the column layouts
count. A rendered line therefore exceeds 80 by whatever the caller prints around it: 84 columns for a
`kc env describe` section blurb (a four-space indent), and the leading indent plus the padded name
column for a `kc catalog` description row — whose last row carries the entry's ports besides.

A word longer than the width is **not cut** — it takes a line of its own and overruns. That is what
keeps a URL, or the dev credential a D147 blurb is allowed to carry, copy-pasteable.

Folding is the only thing that rewrites a line: a folded one carries its leading indent onto every
continuation piece and its internal whitespace runs collapse to one space, while a line that fits is
touched by neither. `kc catalog` hangs a folded description's continuation rows under the description
column with the ports trailing the last one, so an entry renders as one block rather than one row.

`--output=json` folds nothing in either command, and neither does `kc env describe`'s `issues:` detail
— that is the controller's own refusal text and prints whole ([env-describe.md](env-describe.md)).

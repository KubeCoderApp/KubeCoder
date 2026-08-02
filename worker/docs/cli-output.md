# `kc` output conventions

Two conventions every `kc` verb that prints for a human follows: how the caller selects the format,
and how the hand-rolled column layouts measure width. Both are tree-wide by construction — the point
is that no verb is the odd one out. What each verb actually prints lives with that verb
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
**measured** column (a trailing free-text column is left unpadded), then `%-*s` per cell. Every one
of those width passes counts **runes** (`utf8.RuneCountInString`), which is what `fmt` pads `%-*s`
by — so a column is exactly as wide as its widest cell, whatever bytes those runes take.

`kc project`'s status line is the same rule against a different target: it hand-rolls its padding to
put the `[  OK  ]` marker at a terminal **column** count ([project.md](project.md)), and measures
both its prefix — which carries the statement, straight out of the operator's
`.kubecoder/project.yaml` — and its tag in runes for that reason.

Rune count, not display width: an East-Asian wide character or a combining mark counts as one
column, and the module carries no rune-width dependency. There is no shared helper either — the
convention **is** the stdlib call, written at each site; a sixth column site writes the same
one-liner.

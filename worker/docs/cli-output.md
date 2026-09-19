# `kc`'s hand-rolled column layouts

Four verbs lay their human output out as aligned columns computed on the spot — `kc session list`,
`kc project list`, `kc project info` and `kc timer list`: one pass over the cells for the widest in each **measured**
column, then `%-*s` per cell. Every one of those width passes counts **runes**
(`utf8.RuneCountInString`), which is what `fmt` pads `%-*s` by — so a column is exactly as wide as its
widest cell, whatever bytes those runes take.

`kc project`'s status line is the same rule against a different target: it hand-rolls its padding to
put the `[  OK  ]` marker at a terminal **column** count ([project-output.md](project-output.md)),
and measures both its prefix — which carries the statement, straight out of the operator's
`.kubecoder/project.yaml` — and its tag in runes for that reason.

Rune count, not display width: an East-Asian wide character or a combining mark counts as one
column, and the module carries no rune-width dependency. No column layout shares a helper — the
convention **is** the stdlib call, written at each site; a new column site writes the same
one-liner.

**A free-text column is never measured and never padded** — `kc session list`'s title,
`kc project list`'s description and `kc timer list`'s title — so one over-long value cannot widen
that column on every row. What bounds it instead is each verb's own business: `kc session list`
**cuts** its title where there is a terminal width to cut at
([sessions/session-list-cli.md](sessions/session-list-cli.md)), while `kc project list` and
`kc timer list` neither cut nor fold — a long value simply runs past the other rows' ends.

`kc catalog` and `kc env describe` print stacked blocks rather than columns, so no width is computed
for either. What bounds the rows carrying **prose** there is the fold; the rows carrying KubeCoder's
own structured data are printed whole and may run past 80
([cli-text-fold.md](cli-text-fold.md)).

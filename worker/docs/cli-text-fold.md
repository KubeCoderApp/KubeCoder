# The 80-column fold (D253)

Two commands print bodies with no width bound of their own — `kc env describe`'s instruction blurbs,
the env-level one and each per-tool section ([env-describe.md](env-describe.md)), and `kc catalog`'s
entry descriptions and `home overlays:` lists — and both fold them through one shared leaf package,
`internal/clitext`.

Operator-authored text is bounded at **80 columns as rendered**, and a single unbreakable token may
still overrun (D253). The width is a **fixed policy, not a measurement**: the fold consults no
terminal and no environment, so the text reads the same however wide the window is and whether or not
the writer is a terminal — which is what lets whoever authors a blurb predict what a pod will print.

`Fold(indent, text)` takes the **caller's indent** and folds at 80 less that indent's own width,
returning rows that already carry it, so what is measured is the row as it renders rather than the
source line alone. The two indents in play are two columns for `kc env describe`'s env-level blurb and
four for a tool blurb and for a catalog description — budgets of 78 and 76 — so an author gets one
number: a source wrapped at **76** fits wherever it lands.

Only a line wider than its budget folds; one that already fits comes back **byte-identical**, so text
wrapped by hand at the source renders as authored. Folding is the only thing that rewrites a line: a
folded one carries its leading indent onto every continuation piece and its internal whitespace runs
collapse to one space, while a line that fits is touched by neither.

A word longer than the budget is **not cut** — it takes a row of its own and overruns. That is what
keeps a URL, or the dev credential a D147 blurb is allowed to carry, copy-pasteable, and it is why the
bound is stated as it is rather than as a hard 80: an accumulation of words never passes 80, a single
token can.

The rows the fold never sees print whole however wide they are: `kc env describe`'s `capabilities:`
deep links (its `sshd:` row renders at 96 columns), its `ports:` rows carrying URLs and a catalog
entry's `ports:` and `memory limit:` rows and a `secrets:` row marking the variables a deployment-wide
secret arrives as — KubeCoder's own structured data rather than prose — and
`kc env describe`'s `issues:` detail, the controller's own refusal text, altered by nothing in `kc`.
`--output=json` folds nothing in either command.

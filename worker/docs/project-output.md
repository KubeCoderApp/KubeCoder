# What a `kc project` run prints

Output is deliberately spare — the primary consumer is an agent, so token count matters (WK-04). One
status line per statement of the run ([project.md](project.md)), ending `[  OK  ]` or `[FAILED]`;
**on success the command's output is discarded**, on failure the `[FAILED]` line is printed and that
command's captured output is dumped in full — so a `test` or `lint` run, which carries on past a
failure ([project.md](project.md)), dumps every failing command's output in turn. Nothing else is
emitted on the success path.
The shared subprocess runner *does* log every command it runs, but under a CLI arm that handler is
dead, so the line never appears (D155,
[binary-modes.md](binary-modes.md#slog-is-the-daemons-channel-d155)).

## Marker alignment

On a terminal the markers are column-aligned init.d-style: the tag is padded out so its closing `]`
lands **one column short of the right edge** (a single space follows it), which puts every marker in
the same column whatever the statement's length. The width is the **real terminal width**, read
**once at construction** (`NewDeps` → `term.GetSize` on stdout) — there is **no resize handling**, and
the renderer itself never touches a terminal: the width arrives as a `Deps.Width` seam, so the layout
is unit-testable with fakes.

```
backend: poetry install --no-interaction    [  OK  ] 
backend: poetry run pytest --co -q          [FAILED] 
<output of the failed command>
```

## No usable width ⇒ the fixed-gap fallback

A fixed four-space gap between the statement and the tag, no trailing space. This is what a pipe, a
redirect, a capture buffer, and the remote `/projects` fan-out get (its `Deps` carries neither a width
nor a colour decision **by construction**, so the wire transcript can never become terminal-dependent
— see [api/surface-3.md](api/surface-3.md#the-remote-project-command-surface)). The same fallback
catches a statement too long to fit the width and a degenerate width: the padding is never negative
and the statement is **never truncated** — the marker simply runs past the right edge and wraps.

```
backend: poetry install --no-interaction    [  OK  ]
backend: poetry run pytest --co -q    [FAILED]
<output of the failed command>
```

## Marker colour

`[  OK  ]` renders **green** and `[FAILED]` **red** on a colour-capable stdout. The whole decision is
one `colorprofile.Detect` call over stdout and the process environment — `NO_COLOR`,
`CLICOLOR`/`CLICOLOR_FORCE`, `TERM` (including `dumb`), terminfo and the isatty check, in that one call
— so `kc` hand-rolls no detection of its own and inherits the ecosystem's rules rather than inventing a
second set. Anything the library reports at basic ANSI or better counts as capable, and basic ANSI is
what the markers emit (a 16-colour SGR pair and a reset), so nothing is ever downsampled on the way out.

Colour is carried **on the marker, never in the layout**: the padding is measured over the marker's
**text**, so a coloured line puts it in exactly the same column as an uncoloured one, and an uncoloured
line is byte-for-byte what it was. Like the width, the decision is resolved **once at construction** and
reaches the renderer as the `Deps.Color` seam — the render path consults no terminal and no
environment — and its zero value is uncoloured, so a caller that wires neither seam gets the plain
bytes without asking for them.

## `-v` streams everything

`-v`/`--verbose` additionally streams every command's raw output (passing ones too). It is a
**debugging aid and discouraged** — it defeats the terse, token-lean default (WK-05).

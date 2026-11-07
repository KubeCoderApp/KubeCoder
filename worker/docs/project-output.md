# What a `kc project` run prints

Output is deliberately spare — the primary consumer is an agent, so token count matters (WK-04). One
status line per statement of the run ([project.md](project.md)), ending `[  OK  ]` or `[FAILED]`;
**on success only the last lines of the command's output follow** ([the tail](#the-tail-under-a-passing-statement)),
on failure the `[FAILED]` line is printed and that command's output is dumped in full — so a `test` or
`lint` run, which carries on past a failure ([project.md](project.md)), dumps every failing command's
output in turn. The whole output of every statement is kept on disk instead
([the run log](#the-run-log)), and the run names the file in its first line and again in its last.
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
**debugging aid and discouraged** — it defeats the terse, token-lean default (WK-05). Under it no tail is
printed: the passing command's whole output already is.

## The tail under a passing statement

A passing statement's `[  OK  ]` line is followed by the last `Deps.Tail` lines of its output, each
indented four spaces so the marker grid stays scannable. `NewDeps` sets the default of 5 and `--tail N`
overrides it (`0` prints none). Trailing blank lines are dropped first, a blank line inside the tail
stays blank (no trailing indent), and a line that redraws itself with carriage returns — a progress bar
— keeps only its last redraw, the part a terminal would show, so it cannot overwrite its own indent. The
tail reads back at most the output's last 64 KiB, so one enormous line never loads in full.

```
full output: /tmp/kc/project/test-20261011T020506Z-4242.log
backend: poetry run pytest -q               [  OK  ] 
    ........                                          [100%]
    412 passed in 9.81s
full output: /tmp/kc/project/test-20261011T020506Z-4242.log
```

## A killed run names its statement

Each status line is written in two parts: `<component>: <statement>` before the statement runs, the
padding and the marker once it ends. The finished line is the same bytes either way, but a run its
caller kills mid-statement — `timeout(1)`, a tool's time cap, even `SIGKILL`, since no signal handler
is involved — has already printed the log's path and the statement it was in, its line cut off where
the marker would go (KC-218). The log has whatever the statement printed before it was killed.

## The run log

Each run streams every statement's combined output into **one file**,
`/tmp/kc/project/<verb>-<UTC timestamp>-<pid>.log` (`Deps.LogDir`), each statement behind a
`==> <component>: <statement> <==` header and followed by its status line, and **the tail and the
failure dump are read back from that file** — the output is never held in memory, however much a suite
prints. The status lines are the console's in the fixed-gap layout and uncoloured, whatever the
terminal; the console's skip notes and stale-setup warnings stay out. The file is opened at the run's
first statement, so a run that runs nothing leaves none. The run prints `full output: <path>` as the
file opens, before that statement's status line, and again as its last line on every exit path, a
fail-fast stop included; the log's last line is `exit status: <code>`. An agent reads the whole
output and the verdict there instead of re-running the suite, even when the console was cut short.

The timestamp and pid keep **parallel sessions** in one env from clobbering each other's file. After
the run the directory is **pruned to the newest 20 logs** by modification time, across every verb,
never removing the file the run just named — so a pod that is up for days under unattended runs never
grows the directory toward its ephemeral-storage limit. A log that cannot be opened is one warning on
stderr; the run carries on with each statement's output buffered, prints its tails and dumps as usual,
and prints no path.

The log, like the tail, is the CLI's alone. `NewDepsForRepo` leaves `Deps.LogDir` and `Deps.Tail` at
zero, so the remote `/projects` fan-out and the pod-start setup walk buffer each statement as before
and their transcript stays the status lines and failure dumps — no tail, and no line naming a file
the fleet callers cannot open ([api/surface-3.md](api/surface-3.md#the-remote-project-command-surface)).

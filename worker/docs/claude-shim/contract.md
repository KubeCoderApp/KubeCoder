# The `claude` shim: how the worker invokes it

`internal/claudeshim` is a Go stand-in for the `claude` binary covering exactly the two modes the
worker drives — the interactive launch line `BuildClaudeCommand` composes
(`internal/setup/claude.go`) and the headless list `buildArgv` emits
(`internal/headless/process.go`). `cmd/claude-shim` is the binary around it.

This page is the invocation contract — what one run is handed, which argv it accepts, how it ends.
What it then does in each mode is [modes.md](modes.md); what it emits is templated from captures of
the real binary ([goldens.md](goldens.md)); where the suite runs it is
[in-the-suite.md](in-the-suite.md).

## One run is a value

`Options` is the whole injected world of one run — `Args`, `Stdin`, `Stdout`, `Stderr`, `Env`, `Cwd`,
`Pid`, `ManagedSettingsPath`, `Interrupt` — and the library reads nothing of the process it runs in.
`$HOME` comes off `Env` rather than the user database, `Cwd` is a field rather than `os.Getwd`, and
the status file is named after `Options.Pid`. A test therefore drives a whole run in-process with no
built binary, and `cmd/claude-shim`'s `main` is nothing but the process's own world handed over.

`Run` lets argv pick the mode ([modes.md](modes.md)); `RunHeadless` and `RunInteractive` pin it, and
an argv selecting the other mode is rejected exactly as an unknown flag is.

**The import direction is one-way.** `claudeshim` imports nothing from the worker's own packages, so
no shared type keeps what it writes and what the worker reads in agreement — that agreement is
asserted by tests living inside the reader packages instead.

## Strict argv

`--print` decides the mode: the headless list carries it, the launch line does not. The accepted
vocabulary is the two tables the worker emits and nothing else.

- **Interactive** — `--dangerously-skip-permissions`, `--resume <id>`, `--mcp-config <value>`, and
  at most one positional.
- **Headless** — those three plus `--print`, `--verbose`, `--input-format`, `--output-format`,
  `--include-partial-messages`, `--agent`, `--model`, `--effort`, `--disable-slash-commands`, `--strict-mcp-config` and
  `--settings`; no positional at all.

`--mcp-config` is on both tables because both launchers emit it: a `fleetAdmin` environment's tmux
launch line carries the adapter registration exactly as its headless turns do
([../../../docs/platform/fleet-admin.md](../../../docs/platform/fleet-admin.md)).

Anything else exits **2** with the reason on stderr: an unknown flag, a value flag with nothing
following it, a flag from the other mode's table, a positional in headless mode, or a second
positional. Every value but `--resume`'s is accepted and ignored — the answer comes from a capture,
so a model name or a settings payload changes nothing. `--resume`'s value becomes the session id the
run reports; without it the run mints one. The interactive line's single positional is the first
turn's user content, which is how the restore nudge lands
([../sessions/restore-nudge.md](../sessions/restore-nudge.md)).

Rejecting everything outside those tables is the point: a worker-side argv change that forgets the
shim turns the end-to-end tests red instead of passing silently.

| Status | When |
| --- | --- |
| `0` | headless stdin reached EOF; an interactive run's stdin ended or it was interrupted |
| `1` | an unusable `$HOME`, log file, transcript or status file — and the one scripted error turn |
| `2` | an argv outside the tables |

## Signals

Only an **interactive** run installs a handler. `cmd/claude-shim` asks `claudeshim.Interactive` about
its argv first, and on an interactive one catches SIGHUP (what a killed tmux session sends the pane's
process), SIGTERM (what a stopping pod sends) and SIGINT (a hand at the pane); each closes
`Interrupt`, so the run ends at 0 and removes its status file rather than leaving one claiming a
session that no longer runs.

A **headless** run deliberately keeps SIGTERM's default disposition and dies on it. That is how the
engine's `Kill` ends a turn's process at once instead of waiting out `killGrace` before escalating to
SIGKILL.

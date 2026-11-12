# Code style

Style is enforced by `gofmt` and `go vet` — there is no `golangci-lint` and no `go generate` in this
module. The rules below describe what the existing code does, so new code matches it.

## Package layout

The module has two `package main`s — `cmd/worker/main.go`, the one image file's eight modes
([binary-modes.md](binary-modes.md)), and `cmd/claude-shim/main.go`, the `claude` stand-in
([claude-shim/contract.md](claude-shim/contract.md)) — and everything else lives under `internal/`, so
nothing is importable outside the module. One concern per package, and the dependency directions are
the part worth protecting:

- **`server → runtime`**, never the reverse, so a future non-HTTP surface can sit beside `server`.
- **`session` never imports `setup`** — the manager drives launches through an injected interface, so
  the direction stays `setup → session`.
- **`headless → session`**, because the engine allocates names through the shared authority.
- The cross-kind **`drive` coordinator sits above both**, which is why the drive interface itself lives
  in `runtime`: putting it in `drive` would close a cycle.
- **`claudeshim` imports nothing of the worker's own packages**, and only `_test.go` files import it.
  It stands in for a binary the worker spawns, so a shared type between what it writes and what the
  worker reads would make the agreement true by construction instead of asserted.

**Never edit anything under `internal/contracts/`** — it is generated and drift-gated in CI.

Use the right library for the job. There is no stdlib-only constraint: cobra, Bubble Tea,
`golang.org/x/sys`, `golang.org/x/term`, `charmbracelet/colorprofile` and the MCP SDK are all direct
requires, each pinned with a comment when the pin is load-bearing.

## Types + state

Wire types come from `internal/contracts`; the worker's own in-process structs and its tolerant
projections of the controller's documents stay local ([contracts.md](contracts.md)). Never redefine a
wire shape or hand-roll its JSON.

Prefer a small struct over a `map[string]any`. The two JSON **merge** sites — `settings.json` and
`~/.claude.json` — deliberately use a map (unmarshal → mutate → remarshal) to preserve every unrelated
operator or MCP key; that is the one place a map is correct. They **share one atomic-write primitive**
(temp file, fsync, rename, symlink-through, caller-chosen mode) but **diverge in discipline**:
`~/.claude.json` is locked, `0600`, and skips without clobbering on corruption
([setup/claude-json-write-discipline.md](setup/claude-json-write-discipline.md)), while
`settings.json` is unlocked, `0644`, and permissive — Claude holds no lock on it, so a parse error
regenerates from scratch.

## Error handling

API errors go through `internal/problem`, which is the **only** error-writing path — `http.Error`
appears nowhere in non-test code. The slug set and what each means:
[api/problem-json.md](api/problem-json.md).

Setup steps return an `error`, and a non-nil one stops the run and lands on `/readyz`, so "fail
loudly" is correct there. The subprocess wrapper returns an error carrying the captured output on a
non-zero exit.

Swallow errors **only** where a failure must not crash a background loop (the reaper logs and
continues) or when reading optional on-disk state (a missing or unparseable registry decodes to a zero
value; a malformed report body folds nothing). Nowhere else — no empty `if err != nil {}`.

## Logging

**slog is the daemon's channel; the `kc` CLI prints and never logs** (D155, see
[binary-modes.md](binary-modes.md#slog-is-the-daemons-channel-d155)). Which rule applies is decided by
the code's *mode*, not by its package:

- **Daemon-reachable code** — the setup steps, the servers, the capabilities, the session manager —
  uses `log/slog` with structured key/value pairs, never `fmt.Print`.
- **CLI-reachable code** — `sessioncli`, `projectcli`, `lifecyclecli`, `renamecli`, `statuscli`,
  `catalogcli`, `envdescribecli`, `cexec` — **prints**, to an **injected** `io.Writer`, never `slog`
  and never the process globals directly, so the output is testable. A leaf reached only from those —
  `clitext`, which shapes text for two of them — writes to nothing at all: it **returns** the lines
  its caller prints, which satisfies the same rule without needing a writer.
- **Shared code reached from both** — the `internal/exec` runner — logs. It is the daemon's line, and
  it disappears by itself under the CLI's dead handler.

Log at `INFO` for lifecycle milestones, `WARN` for recoverable degradations (a resume that did not
survive, falling back to fresh), and `ERROR` inside swallow-and-continue handlers. **Never log
secrets** — log "credential store wired", never the token.

## Doc comments

Every package under `internal/` opens with a `// Package X` doc comment stating what it does; only the
generated `contracts` package lacks one. Where a package implements a recorded decision, the comment
cites it — `internal/cexec`, `internal/clitext` and `internal/clidocs` among others. Keep the
convention: a new package's comment should say what it owns and, when there is one, name the decision
it implements.

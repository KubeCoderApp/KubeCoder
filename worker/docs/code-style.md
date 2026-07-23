# Code style

The worker is a small Go module (`github.com/pvginkel/KubeCoder/worker`, go 1.24). Style is
enforced by `gofmt` and `go vet`; the rules below describe what the existing code does so new
code matches it.

## Formatting + vet

- Run `gofmt -l .` from `worker/` before committing — it must print nothing. CI runs the same
  check (`test -z "$(gofmt -l .)"`) and fails on any unformatted file.
- Run `go vet ./...` (clean) and `go build ./...` (clean) before handing work back.
- Use the right library for the job. There is no stdlib-only constraint; add a focused,
  well-maintained dependency when it is the better tool (e.g. a TUI library for the connect CLI,
  D072), and keep the kaniko/Dockerfile build able to fetch modules.

## Package layout

- `cmd/worker/main.go` is `package main` — the only entrypoint. Everything else lives under
  `internal/` so nothing is importable outside the module.
- One concern per package: `config`, `runtime`, `setupstate`, `setup`, `setupstatus`, `exec`,
  `claudemd`, `session`, `sessioncli`, `headless`, `drive`, `capability`, `cexec`, `mcp`, `notify`,
  `localclient`, `vscodeext`, `status`, `problem`, `server`. The HTTP layer (`internal/server`)
  depends on `internal/runtime` + the capability/setup packages, never the reverse — keep that
  direction so a future non-HTTP surface can sit beside `server`. The `session` package never imports
  `setup` (the manager drives launches through an injected interface), keeping the direction
  `setup → session`; `headless → session` (the engine allocates through the shared name authority),
  and the cross-kind `drive` coordinator sits above both (`drive → {session, headless}`), so the
  runtime-level drive event/interface stay in `runtime` to avoid a cycle.
- **Never edit anything under `internal/contracts/`** — it is generated (slice 001) and
  drift-gated in CI.

## Types + state

- Wire types come from the generated `internal/contracts` package. The worker's own structs
  (`config.Config`, `runtime.Runtime`, `claudemd.Context`, `setupstate.Step`) are *in-process*
  state, not wire types, and stay local. Never redefine a wire shape or hand-roll its JSON.
- Prefer a small struct over a `map[string]any` for structured in-process state. The two JSON
  *merge* sites (`settings.json`, `~/.claude.json`) deliberately use `map[string]any`
  (unmarshal → mutate → remarshal) to preserve every unrelated operator/MCP key — that is the
  one place a map is correct. The two sites **share one atomic-write primitive** (`atomicWriteJSON`:
  temp + fsync + rename, symlink-through, caller-chosen mode) but **diverge in discipline**:
  `~/.claude.json` is locked-atomic and best-effort (it interoperates with Claude Code's directory
  lock and skips-without-clobbering on corruption — see
  [setup/claude-json-write-discipline.md](setup/claude-json-write-discipline.md)), while
  `settings.json` is unlocked and permissive (Claude holds no lock on it; a parse error regenerates
  from scratch). Only `~/.claude.json` carries the lock + re-read-and-merge + best-effort wrapper.

## Error handling

- API errors go through `internal/problem`: build a `*problem.Error` with a status, a
  `contracts.ProblemType` slug, and a title, then `problem.Write(w, err)` serialises it as RFC
  9457 `application/problem+json`. The worker emits `unauthenticated` (401), `not-found` (404),
  `capability-unavailable` (409), and `internal` (500). Never write ad-hoc error JSON.
- Setup steps return an `error`; a non-nil error from a step is recorded on `/readyz` by
  `setupstate.RunSetup`, which stops the run — so "fail loudly" is correct for a setup step.
  The subprocess wrapper (`internal/exec`) returns an error including captured output on a
  non-zero exit.
- Swallow errors **only** where a failure must not crash a background loop (the session reaper
  logs and continues) or reading optional on-disk state (a missing/parse-failed registry decodes to a
  zero value; a malformed localhost report body folds nothing). Do not swallow elsewhere — no empty
  `if err != nil {}`.

## Logging

- **slog is the daemon's channel; the `kc` CLI prints and never logs** (D155, see
  [binary-modes.md](binary-modes.md#d155--slog-is-the-daemons-channel-the-kc-cli-emits-no-slog)).
  Which of the two rules below applies is decided by the code's *mode*, not by the package:
  - **Daemon-reachable code** (the setup steps, the servers, the capabilities, the session manager):
    use `log/slog` with structured key/value pairs, never `fmt.Print`.
  - **CLI-reachable code** (`sessioncli`, `projectcli`, `synccli`, `renamecli`, `cexec`): **print** —
    to an **injected** `io.Writer` for stdout/stderr, never `slog`, and never the process globals
    directly (so the output is testable). `dispatch` installs a dead slog handler on every non-daemon
    arm, so a stray log line from a CLI path is silently dropped, not shown.
  - Shared code reached from both (`internal/exec`'s `OSRunner`) logs: it is the daemon's line, and
    it disappears by itself under the CLI's channel.
- `dispatch` (`cmd/worker/main.go`) installs the default handler once, per mode — the daemon's text
  handler at `INFO` on stderr, the CLI's silent one.
- Log at `INFO` for lifecycle milestones (`run`, "rendered CLAUDE.md…", "starting tunnel",
  "worker serving", "linked tunnel auth to shared dir…", "removed stale tunnel lock"), `WARN` for
  recoverable degradations (resume didn't survive → fresh fallback), and `ERROR` inside the
  swallow-and-continue handlers. **Never log secrets** — the `GH_TOKEN` / git-credentials
  content must never appear in a log line (log "credential store wired", not the token).

## Doc comments

Every package opens with a short doc comment that states what it does and anchors it to the
relevant DNNN decision / `worker.md` requirement (see `internal/setup/claude.go`,
`internal/server/auth.go`). Keep that convention: a new package's comment should cite the spec
it implements.

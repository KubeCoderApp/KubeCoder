# Testing

A feature without a test is incomplete. Tests gate readiness, auth, the setup state machine,
and every capability the worker exposes.

## Layout

- Tests live beside the code as `*_test.go` (Go convention), one per source file/area:
  `internal/server/server_test.go`, `internal/config/config_test.go`,
  `internal/setupstate/state_test.go`, `internal/setup/{github,hooks,claude,steps}_test.go`,
  `internal/capability/{claudecode,codetunnel}_test.go`, `internal/claudemd/render_test.go`,
  `internal/status/writer_test.go`.
- Shared test fixtures live in `internal/internaltest` (a `Config` factory + fake capability
  handlers), imported only from `_test.go` files — the Go analogue of the old `conftest.py`.

## Running

```bash
go test ./...            # the whole worker module
go test -race ./internal/setupstate/...   # the state machine runs clean under -race
```

## Fixtures (`internal/internaltest`)

- **`internaltest.MakeConfig(opts)`** → a `*config.Config` with sane defaults
  (`ControlToken="env-token"` when `HasToken`, tunnel enabled, `GithubLevel="rw"`,
  `EnvId="ns-proj-abc123"`, `Cwd="proj"`). Override per test via the `SettingsOpts` fields
  (`Home`, `WorkRoot`, `Tunnel`, `TunnelName`, `GithubLevel`, `VscodeData`,
  `AutoStart`, …).
- **`internaltest.MakeRuntime(opts)`** → a full `*runtime.Runtime` with `FakeClaudeCode` +
  `FakeCodeTunnel` matching the tunnel flag, used by anything needing the wired-together
  capabilities (server, BuildSteps tests).

Prefer extending these factories over hand-constructing `WorkerEnvConfig` / `Config` inline.
Pass real `t.TempDir()` dirs for `Home` / `WorkRoot` whenever a test touches the filesystem. The
worker's private state dir (where `runtime-state.json` lives) is a fixed path; point it at a
`t.TempDir()` via `internaltest.UseStateDir(t, dir)` (or `SeedRegistry`, which calls it) so a test
never touches the real `/var/lib/kubecoder-worker`. The SessionStart-hook report fold is staged via
`internaltest.StageReport(holder, name, report)` (the in-memory holder replaces the old marker file).

## API tests — `httptest`

`server_test.go` drives the built handler (`server.New(rt)`) through `net/http/httptest`
(the Go analogue of FastAPI's `TestClient`). The standard pattern to get a *ready* handler:
build an empty `setupstate.New(nil)`, `setupstate.RunSetup(nil, state)` (no steps →
immediately ready), assign `rt.SetupState = state`. Assert on both the status code and, for
error paths, the problem+json `type` slug **and** the `application/problem+json`
content-type. Surface-③ JSON bodies are checked by *decoding* into the contract type and
asserting fields, not by comparing raw bytes (D067: the Go `omitempty` projection is
parse-compatible, not byte-identical, with the old Python worker).

## Faking I/O — no real binaries or network

Tests must be hermetic — there is no real `git`/`tmux`/`code`/`jq` and no network — so every
external effect is faked through an injectable seam:

- **subprocess / git** — `github_test.go` / `hooks_test.go` pass a `recordingRunner`
  implementing `exec.Runner` that captures command specs; assertions are made on the recorded
  argv plus real files the step writes (`.git-credentials` content + `0600` mode) under
  `t.TempDir()`.
- **tmux / launch flow** — `claude_test.go` builds a `Launcher` and overrides its seams
  (`tmuxAlive`, `readRecord`, and the survival decision) to drive the resume → survival-poll →
  fresh-fallback logic without launching anything. A `fakeClock` (advancing `monotonic` on
  `sleep`) makes the settle-window poll deterministic — no test ever sleeps.
- **tunnel** — `codetunnel_test.go` exercises the parse/state core by feeding raw CLI stdout
  lines to the unexported `handleLine` (same-package test) and asserting the resulting
  `TunnelState`; the shared-auth login symlink (`linkSharedAuth`) and the Start-time stale-lock clear
  (`clearStaleLock`) are checked against real `t.TempDir()` dirs. The process is never spawned — `start()`'s
  `running()` re-entry guard and the settle/poll loop are tested via an injectable `spawner` seam +
  `fakeTunnelClock`.
- **filesystem** — `writer_test.go` asserts the atomic write leaves no `.tmp` leftover and that the
  run loop swallows a write error. `claudeconfig_test.go` exercises the `~/.claude.json` lock + atomic
  write for real under `t.TempDir()`: the **filesystem and the worker's own mkdir lock are controlled
  components** (root `docs/conventions/real-implementation-testing.md`), so held/stale-lock cases
  manipulate the lock dir **directly on disk** (`os.Mkdir` a held lock, `os.Chtimes` to backdate its
  mtime for a stale takeover) rather than a fake-Claude goroutine, and lock mechanics run against the
  unexported `acquireClaudeLock` with a **tiny threaded `lockOpts`** budget (near-zero backoff) for
  speed + determinism. Assert: no `.tmp*` leftover and **0600** after an atomic write; a corrupt
  existing `~/.claude.json` leaves the bytes **byte-for-byte unchanged** (skip, never `{}`-rewrite);
  `settings.json` is still written while the `~/.claude.json` lock dir is held (not lock-gated); and
  N concurrent seeds under `-race` yield valid JSON with every pre-existing key preserved. The
  worker-vs-live-Claude interlock is a deploy-owed check (the v2.1.201 disassembly is the probe).
- **byte-fidelity goldens** — `render_test.go` asserts the rendered `CLAUDE.md` (from the single
  embedded Go `text/template`, D054) is byte-equal to the committed `testdata/*.golden`;
  `claude_test.go` asserts the `SessionStart` hook script is byte-equal to its golden. Edit the
  template, then refresh the golden — never hand-edit a golden. Refresh the `render_test.go`
  goldens with `go test ./internal/claudemd -run TestGoldenByteEqual -update`, which rewrites
  `testdata/*.golden` from the current render.
- **the generated `kc` CLI reference** — the same `-update` shape, but the golden is the *manual*:
  `cmd/worker/clidocs_test.go` asserts the committed pages under `manual/docs/reference/cli/` are this
  tree's own help output, and `-update` regenerates them (that command IS the generator the CI drift
  gate runs). See [binary-modes.md](binary-modes.md#the-generated-cli-reference).

When a step reads/writes config (`settings.json`, `.claude.json`, session record), point `Home` at
`t.TempDir()` and assert on the file the step produced. The per-env `CLAUDE.md` now renders to
`Config.ManagedClaudeMdDir` (`/etc/claude-code/CLAUDE.md`), so **every test that drives
`RenderAndInstallClaude` MUST inject a `t.TempDir()` `ManagedClaudeMdDir` via `SettingsOpts`** — the
render `MkdirAll`s that dir unconditionally and `MakeConfig` defaults it to the real `/etc/claude-code`,
which is not writable under the uid-1000 CI golang stage (an un-overridden render test is red in CI,
and would silently pollute `/etc/claude-code` if run as root).

## A fixture must carry the real thing, not a prop for it

A transcript fixture carries **real records in the shape Claude actually writes**. This is a scar,
not a style note: `lastActivityAt` shipped deriving from the transcript's **mtime**, and the suite
could not catch it **structurally**. The fixtures wrote one line and `os.Chtimes`'d the file to a
chosen mtime, then asserted that mtime came back — the *content was irrelevant to every assertion*,
so no test could put a real `bridge-session` line after a real message. Worse, the record they wrote
(`{"type":"summary",…}`) occurs **0 times** across the ~5,900 live transcripts under
`~/.claude/projects`. A fixture that is a prop for the signal under test can only re-assert the
implementation; it cannot falsify it. Live verification caught it instead, against prd, after a
deploy.

Two rules follow, and the last-activity suite now embodies both:

- **Assert on the real signal, and let the wrong signal disagree.** Those fixtures now stamp the
  file's mtime to a deliberately *wrong* instant, so a derivation that ever reads it again fails ~20
  tests instead of passing them. If a fixture's two signals agree, the test cannot tell you which one
  the code read.
- **Shape fixtures from captured reality**, per the faking policy below — Claude Code's transcript is
  a real tool's output, so a census of live transcripts (`~/.claude/projects`) beats an imagined
  record shape. The bookkeeping types and the timestamp-vs-none split are measured facts; the
  `"type":"summary"` fixture was an imagined one.

## What "covered" means

A change is covered when: each new branch of behaviour has a test (success **and** the failure
/ skip / fallback path), error responses assert the status code *and* the problem+json `type`,
and any external command or file effect is verified through a recorder/fake or a real
`t.TempDir()` artifact — never by hitting a live binary, network, or the real home dir.

## Validation boundary

The subprocess-touching end-to-end behaviour — the real `code` CLI, real tmux
launch/resume/survival, and live `code tunnel` stdout parsing — cannot be validated in the
sandbox. Unit-test the decision points with fakes; final sign-off of those paths requires the
operator's live-cluster validation (LV-01). Do not claim them as sandbox-verified.

## Faking policy (settled)

Fake only what we don't control (root `docs/conventions/real-implementation-testing.md`). tmux and
git are controlled binaries and belong under real test coverage (throwaway `tmux -L` servers,
scratch repos in `t.TempDir()`); the seam-faked suite is a legacy exception with migration tracked
on the Triage board (CI's golang stage gains tmux in the same slice). Until it lands: any change
that composes or parses a real tool's CLI must probe the real binary ad hoc in the sandbox and
shape fakes from captured output — imagined fixtures are how four tmux-class defects escaped to
prod. Truly external effects (the MS tunnel relay, the network) stay faked.

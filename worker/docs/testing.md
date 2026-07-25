# Testing

A feature without a test is incomplete. The module carries roughly 1.7 lines of test to every line of
production code, all in plain stdlib `testing` — there is no assertion library.

## Layout and running

Tests live beside the code as `*_test.go`. Shared fixtures live in `internal/internaltest`, imported
only from test files — the Go analogue of a `conftest.py`.

```bash
go test -race ./...      # the whole worker module — CI runs exactly this
```

`-race` is not optional here. Race assertions are spread across the module (the setup state
machine, the `notify`/`opensession` hubs, `session`'s `TestStateMachineRaceFree`, the `cwds`
cache); without the flag they compile and pass without checking anything. It costs ~3s on the
full module, so there is no reason to run the plain form.

## Fixtures (`internal/internaltest`)

- **`MakeConfig(opts)`** → a `*config.Config` with sane defaults, overridable per test through
  `SettingsOpts`.
- **`MakeRuntime(opts)`** and its variants → a wired `*runtime.Runtime` with the fake capabilities,
  used by anything needing the capabilities tied together.
- Fakes for every injected seam: claude-code, code-tunnel, sessions, drive, notifier, open-signaler,
  cwds and projects.

Prefer extending these factories over hand-constructing config inline. Pass real `t.TempDir()`
directories whenever a test touches the filesystem. Two fixed paths need explicit redirection:

- the **private state dir**, via `UseStateDir(t, dir)` (or `SeedRegistry`, which calls it), so a test
  never touches the real `/var/lib/kubecoder-worker`;
- **`ManagedClaudeMdDir`**, which every test driving `RenderAndInstallClaude` **must** point at a
  `t.TempDir()`. The render `MkdirAll`s it unconditionally and the factory defaults it to the real
  `/etc/claude-code`, which is not writable under the CI golang stage's uid — so an un-overridden
  render test is red in CI and would pollute `/etc/claude-code` if run as root.

The SessionStart-hook report fold is staged through `StageReport`.

## API tests — `httptest`

Server tests drive the built handler through `net/http/httptest`. The pattern for a *ready* handler:
build an empty setup state, run it with no steps so it is immediately ready, and assign it to the
runtime. Assert on the status code and, for error paths, on the problem+json `type` slug **and** the
content type.

Surface-③ JSON bodies are checked by **decoding into the contract type** and asserting fields, never by
comparing raw bytes: the Go projection is parse-compatible, not byte-identical
([contracts.md](contracts.md)).

The route inventory itself is fixture-driven — a shared JSON fixture is asserted against the live mux,
with a negative self-check so one-sided path or status drift fails ([api/surface-3.md](api/surface-3.md)).

## Faking I/O

Tests are hermetic — no real `git`, `tmux`, `code` or network — so every external effect is an
injectable seam:

- **subprocess and git** — a recording runner captures command specs; assertions are made on the
  recorded argv plus the real files the step writes under `t.TempDir()`, including their modes.
- **tmux and the launch flow** — the launcher's seams are overridden to drive the
  resume → survival-poll → fresh-fallback logic without launching anything, with a fake clock so the
  settle-window poll is deterministic. **No test ever sleeps.**
- **the tunnel** — the parse and state core is exercised by feeding raw CLI stdout lines to the
  unexported line handler and asserting the resulting state. The process is never spawned; the
  re-entry guard and the poll loop go through an injectable spawner and clock.
- **the filesystem, where we own it** — the `~/.claude.json` lock and atomic write run **for real**
  under `t.TempDir()`. The filesystem and the worker's own mkdir lock are controlled components, so
  held and stale-lock cases manipulate the lock directory directly on disk rather than through a fake,
  with a tiny threaded backoff budget for speed.
- **a real shell, for cexec** — the assembled command bodies are exercised against a pinned static
  busybox, so the quoting and export composition are checked against a real shell rather than only
  against expectations.
- **the TUI** — the picker is driven through `teatest`.

## Goldens

Three golden families, all refreshed with `-update` and **never** hand-edited:

- the rendered `CLAUDE.md` ([setup/claude-md-template.md](setup/claude-md-template.md));
- the SessionStart hook script;
- the generated `kc` CLI reference, where the golden is the *manual* itself and the `-update` command
  **is** the generator the CI drift gate runs
  ([binary-modes.md](binary-modes.md#the-generated-cli-reference)).

The contracts fixtures under `internal/contracts/testdata` are goldens in effect, produced by the
Python emitter and checked by a byte-equal round-trip.

## A fixture must carry the real thing, not a prop for it

A transcript fixture carries **real records in the shape Claude actually writes**. This is a scar, not
a style note: `lastActivityAt` shipped deriving from the transcript's **mtime**, and the suite could
not catch it structurally. The fixtures wrote one line and stamped the file's mtime to a chosen
instant, then asserted that instant came back — the *content was irrelevant to every assertion*, so no
test could put a real bookkeeping line after a real message. Worse, the record type they wrote occurs
**zero** times across the live transcripts. A fixture that is a prop for the signal under test can only
re-assert the implementation; it cannot falsify it. Live verification caught it instead, after a
deploy.

Two rules follow, and the last-activity suite embodies both:

- **Assert on the real signal, and let the wrong signal disagree.** Those fixtures now stamp the mtime
  to a deliberately *wrong* instant, so a derivation that ever reads it again fails ~20 tests instead
  of passing them. If a fixture's two signals agree, the test cannot tell you which one the code read.
- **Shape fixtures from captured reality.** A census of live transcripts beats an imagined record
  shape; the bookkeeping types and the timestamp split are measured facts.

## What "covered" means

A change is covered when each new branch has a test — success **and** the failure, skip or fallback
path — error responses assert the status code *and* the problem+json slug, and any external command or
file effect is verified through a recorder, a fake, or a real `t.TempDir()` artifact. Never by hitting
a live binary, the network, or the real home directory.

## Validation boundary

The subprocess-touching end-to-end behaviour — the real `code` CLI, real tmux launch/resume/survival,
live `code tunnel` stdout parsing — cannot be validated in the sandbox. Unit-test the decision points
with fakes; final sign-off of those paths requires the operator's live-cluster validation. Do not claim
them as sandbox-verified.

## Faking policy

Fake only what we do not control
([real-implementation-testing.md](../../docs/conventions/real-implementation-testing.md)). tmux and git
are controlled binaries and belong under real coverage — throwaway `tmux -L` servers, scratch repos in
`t.TempDir()`; the seam-faked suite is a tracked exception awaiting CI's golang stage gaining tmux.
Until then, any change that composes or parses a real tool's CLI must probe the real binary ad hoc and
shape fakes from captured output — imagined fixtures are how four tmux-class defects escaped to prod.
Truly external effects, the tunnel relay and the network, stay faked.

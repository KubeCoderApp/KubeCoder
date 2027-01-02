# Testing

A feature without a test is incomplete. The module carries roughly 1.9 lines of test to every line of
production code, all in plain stdlib `testing` — there is no assertion library.

## Layout and running

Tests live beside the code as `*_test.go`. Shared fixtures live in `internal/internaltest`, imported
only from test files — the Go analogue of a `conftest.py`. `internal/tmuxtest` is the same shape (a
production-tree package whose only consumers are `_test.go` files, as stdlib's `net/http/httptest`
is): it exists because the throwaway-tmux recipe below spans three packages and is safety-critical, so
there is exactly one audited copy of it.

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
- Fakes for every injected seam: code-tunnel, sshd, the editor, the HTTPS ports, sessions, drive, notifier,
  open-signaler, cwds and projects.

Prefer extending these factories over hand-constructing config inline. Pass real `t.TempDir()`
directories whenever a test touches the filesystem, and **assume no host path exists beyond the one
`t.TempDir()` hands back**: a fixture that defaulted its working directory to `/work` passed in the
sandbox, where the checkout makes that path real, and failed on the CI agent, whose workspace is its
own and where nothing does. Two fixed paths need explicit redirection:

- the **private state dir**, via `UseStateDir(t, dir)` (or `SeedRegistry`, which calls it), so a test
  never touches the real `/var/lib/kubecoder-worker`;
- **`ManagedClaudeMdDir`**, which every test driving `RenderPolicy` or `InstallClaude` **must**
  point at a `t.TempDir()`. The render `MkdirAll`s it unconditionally and the factory defaults it to
  the real `/etc/claude-code`, so an un-overridden render test reaches outside its own temp dir —
  failing where that path is not writable and polluting a real system directory where it is — and
  an un-overridden step test reads whatever outcome the real path holds.

The SessionStart-hook report fold is staged through `StageReport`. The advisory setup status is staged
through `SeedSetupStatus` — or `SeedFinalSetupStatus`, which publishes it as the sequence's *terminal*
status the way the real last publish does, and is what a test needs to reach the state where
`GET /status` reports `setupFinal`.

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

The MCP listener is driven the same way over the **real** go-sdk handler rather than a stand-in: a raw
initialize handshake, then the standing GET the SDK parks, so the shutdown drain that ends it is
proved against the pinned SDK's own behaviour ([startup-and-lifecycle.md](startup-and-lifecycle.md)).
A future SDK bump that changes how that GET terminates fails here.

## Real binaries, and what stays faked

The tools the worker shells out to are controlled components, so the seams that spawn them drive the
real thing, one throwaway instance per test:

- **tmux** — exact-match targeting (has-session, kill, the attach target), the attached-session query,
  the [phantom-attach reaper](sessions/phantom-attach-reaper.md)'s client-level list and detach,
  and the whole launch chain `BuildClaudeCommand` composes, its chained `set-option`s included. Each
  test takes a private server from `internal/tmuxtest` and **never operates on a server it did not
  itself create** — a safety rule before a hygiene one, because the container the gate runs in shares
  `/tmp` with the dev container and inherits its `$TMUX`, so an unisolated kill would take the
  operator's own session with it. Isolation is environmental (`TMUX` and `TMUX_PANE` removed, a
  per-test `TMUX_TMPDIR`), not a socket flag: every production call is socket-less, so a server
  started under `-L` would not be the one the code under test talks to. `tmuxtest.New` proves that
  redirection before a test runs anything destructive. The launched `claude` is the shim below,
  reached through the launch home's `~/.profile`; blocking on the pane's stdin as the real binary
  does, it also holds the session up for the tmux-side assertions.

  `New` hands the test back a socket with **no server behind it**: the probe that proves the
  redirection starts one, and `New` kills it and confirms it gone rather than trusting tmux's
  exit-empty timing. Two things rest on that. A pane's environment comes from the *server's* global
  environment, captured from the client that started it, so a probe server still up when the launch
  tests run would strip the launcher's `HOME` override from the pane — silently, as a launch that
  never reaches its shim. And a `new-session` then has no closing server to connect into — the
  window CI's `server exited unexpectedly` failures were diagnosed to, removed rather than raced.

  Every tmux command the helper issues is re-run while tmux answers `server exited unexpectedly` or
  `lost server`, on a deadline: a server on its way out or not yet up is waited through rather than
  reported. A settled answer comes back on the first try — `no server running` above all, which
  several tests assert on. Both guards are covered by the helper's own tests, because a suite they
  have quietly stopped protecting still passes on a quiet machine and only reds on CI, weeks later.
- **`claude`** — the exception in both directions. It is not a component we control, so faking it is
  allowed; what stands in for it is nonetheless a real process built from this module, the shim under
  `cmd/claude-shim`, whose emitted stream, transcript, status and hook bodies are templated from
  captures of the real binary. The
  headless engine spawns it through the real `osSpawn` and the launch chain above reaches it under
  real tmux, so both modes the worker drives run against a process on every `go test ./...`. Its
  contract is [claude-shim/contract.md](claude-shim/contract.md); the bindings, the one test that
  spawns a `claude` of its own because it needs a turn held open, and the accepted risk a
  reimplementation carries, are [claude-shim/in-the-suite.md](claude-shim/in-the-suite.md).
- **git** — the github-auth step's read-before-write config handling runs against a scratch home in
  `t.TempDir()`. Git's global scope is two files and `$XDG_CONFIG_HOME`/`$GIT_CONFIG_GLOBAL` outrank
  `HOME`, so the fixture neutralises those too and asserts every key it reads came from the scratch
  file; a stranded `~/.gitconfig.lock` is what produces a genuine write failure, real git refusing to
  write through one while reading past it. Launch-cwd discovery runs real git over a `t.TempDir()`
  work root, each case of the shared launch-folder fixture laid out there with the host's global and
  system config kept out
  ([sessions/launch-cwd-discovery.md](sessions/launch-cwd-discovery.md#one-rule-two-implementations-d309)).
- **the cexec transport, its shell and its terminal** — the production socket path runs over an
  in-process exec daemon; the assembled command bodies run under the host's real `bash`, so quoting
  and the interaction between a natively applied environment and a login profile are checked against
  a real shell; and the production Exec seam runs both of its stdin decisions, its interactive arm
  through a pty the test allocates and installs as this process's own stdio. Nothing in this suite
  reaches the network.
- **the filesystem, where we own it** — the `~/.claude.json` lock and atomic write run under
  `t.TempDir()`. The filesystem and the worker's own mkdir lock are controlled components, so held
  and stale-lock cases manipulate the lock directory directly on disk rather than through a fake,
  with a tiny threaded backoff budget for speed.

A missing tmux or git is a **suite failure, not a skip**, so neither CI nor the sandbox can go green
having silently skipped this coverage. **No test sleeps for an outcome**, here or above the
binaries: where a real component has to be waited for, the wait is a deadline that returns the
instant the component answers — a handshake over a fifo, tmux's own `%session-changed`, a fd reaching
end-of-file — and where the component only answers when asked again, a poll on that same deadline
with a step between tries. Either way the bound only decides how long a wedged run takes to become a
failure, and no test is paced by a fixed sleep.

What stays faked is what sits *above* those binaries, or outside the pod:

- **the launch flow's decision logic** — the resume → survival-poll → fresh-fallback dance goes
  through the launcher's own interface with a fake clock, so the settle-window poll is deterministic.
  That interface is ours, sitting above tmux; it is not a tmux seam.
- **subprocess, for the advisory steps** — a recording runner captures the apt, project-walk and
  `setup:` command specs; assertions are made on the recorded argv plus the real files the step writes under
  `t.TempDir()`, including their modes.
- **the tunnel** — the parse and state core is exercised by feeding raw CLI stdout lines to the
  unexported line handler and asserting the resulting state. The process is never spawned; the
  re-entry guard and the poll loop go through an injectable spawner and clock.
- **sshd** — the same shape: a fake process yields the daemon's log lines, so the banner parse, the
  login line, the state transitions, the restart backoff and the SIGHUP a host-identity push sends
  are driven without OpenSSH. The rendered `sshd_config` and `authorized_keys` are asserted as real
  files under a `t.TempDir()` the config's `SshdDir` points at, and the open-session count reads a
  `/proc` fixture laid out under one, a process tree in OpenSSH 10.0's layout.
- **the editor** — `code serve-web` is a stand-in on both sides of the gate. Supervision runs a
  stand-in process behind the `Editor.spawn` seam that serves, crashes or hangs, so the starts, the
  restart backoff and the states are driven without VS Code; the gate fronts a stand-in HTTP and
  WebSocket server listening for real on a Unix socket under a `t.TempDir()` the config's
  `EditorSocket` points at. Each mimics what a probe of the real `serve-web` showed — the refusal
  over a leftover socket file, the headers a page load answers with, the policy built from
  `X-Forwarded-Host` or `Host`, the WebSockets held open — and the reap is proved on a real `sh` in
  its own process group that leaves a background process behind, as `serve-web` leaves its server.
- **the HTTPS ports** — the listeners, the TLS and the WebSockets are real, and what is stood in for is what
  is at either end: the repository's program, by an HTTP server on loopback, and the controller's CA, by
  one that each test makes with its keys as it runs.
- **the headless engine's spawn seam**, for the interleavings a real process cannot be asked for — a
  cancel landing inside the spawn, an orphaned turn, a torn line. Those tests drive a fake process,
  and that fake **honours the turn context exactly as the real spawn does**: it installs the
  cancel-kills-the-process watcher before the process is published, so a cancel landing at any point
  — including while the engine is still inside spawn — kills it and closes its line stream. A fake
  that dropped the context would prove only that the engine works when the interrupt happens to land
  late, and the losing interleave is pinned by a test that parks the spawn and interrupts inside it.
  The fake's fidelity is not taken on trust: one scenario set runs against it and against the real
  spawn alike ([claude-shim/in-the-suite.md](claude-shim/in-the-suite.md)).
- **the TUI** — the picker is driven through `teatest/v2`, which runs the real Bubble Tea event
  loop headlessly, so even the escape pairs the program emits — the alternate-screen enter/leave and
  the mouse-reporting enable/reset — are assertable without a terminal.

## Goldens

Three golden families:

- the rendered `CLAUDE.md` ([setup/claude-md-template.md](setup/claude-md-template.md)), refreshed
  with `go test ./internal/claudemd -update` and **never** hand-edited;
- the generated `kc` CLI reference, where the golden is the *manual* itself and its `-update` command
  **is** the generator the CI drift gate runs
  ([binary-modes.md](binary-modes.md#the-generated-cli-reference));
- both generated Claude Code hook scripts — the SessionStart reporter and the turn-boundary
  signaller. This family has **no** `-update`: `internal/setup` compares each script against its
  golden byte-for-byte and offers no way to rewrite one, so a deliberate change to a script is
  applied to its golden by hand in the same edit.

The contracts fixtures under `internal/contracts/testdata` are goldens in effect, produced by the
Python emitter and checked by a byte-equal round-trip.

The `claude` shim's captures are a different kind and are not in that count: they come off a real
`claude` through `internal/claudeshim/goldens/capture.sh`, which needs a dev container and so is
never a gate step, and no `-update` flag refreshes them
([claude-shim/goldens.md](claude-shim/goldens.md)).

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
- **Shape fixtures from captured reality.** Fixtures built from real transcripts beat an imagined
  record shape.

## What "covered" means

A change is covered when each new branch has a test — success **and** the failure, skip or fallback
path — error responses assert the status code *and* the problem+json slug, and any external command or
file effect is verified against the real thing where we control it: the binary's own behaviour, and
the artifact the step writes under `t.TempDir()`. A recorder or a fake covers only what is left. Never
the real home directory — a real-binary test redirects every path the tool could resolve, and proves
the redirection rather than assuming it.

**Wiring is covered only by a test that leaves the wiring alone.** A constructor that field-injects
its collaborators hands every factory a seam to override, and an overridden seam says nothing about
what the constructor put there: `session.NewManager` fills in `kill`, `now`, `titler`, `statusSignal`,
`openSignaler` and the create path's `dispatchWatch`, and `headless.NewEngine` and `runtime.New` each
default a `statusSignal` / `StatusSignal` no-op the same way, and the package's shared factories pin `now`
and swap `kill` for a recorder. On a suite built from those factories alone, replacing
`kill: killTmuxSession` with a no-op ships a `Stop` that kills no tmux session and goes green — the
mutation that names the class. So each of those defaults has a test that builds through
`NewManager` and holds that one seam at the value the constructor gave it
(`manager_defaults_test.go`, plus `TestNewManagerWiresTranscriptTitler` and
`TestStartProductionDispatchIsAsync`). They assert the wiring and stop there — what the wired
function itself guarantees is covered where that function is tested, `killTmuxSession`'s guards
against a real tmux server included.

## Validation boundary

The boundary is what no test home supplies: the real `claude` and `code` binaries are baked into the
dev image alone, and `code tunnel`'s stdout comes from Microsoft's relay. Behaviour that depends on
them — that a real Claude accepts the argv the worker composes, writes the artefacts the worker reads
and honours `--resume`; live tunnel parsing; the real editor behind the real gate, a browser's
workbench and its WebSockets through it — still needs the operator's live-cluster validation and
must not be claimed as sandbox-verified. Two halves of the launch path have left the set: **tmux**,
whose chain, targeting and attach query are proved here against a real server, and the launched
process itself, which is the shim running under that same real tmux. The shim is a reimplementation,
so it narrows the boundary rather than emptying it
([claude-shim/in-the-suite.md](claude-shim/in-the-suite.md)).

The reaper's ancestry fence is in the set for the same reason: there is no VS Code `ptyHost` in the
sandbox, so **no test reads a real `/proc`** — the scan is pointed at a fixture tree per test, which
proves the walk and its fail-closed cases but not that a live window's process tree has the shape the
fence expects.

The write-scope box is in the set as well. It needs an AppArmor profile that lets a process mount
inside a user namespace it owns, and under any other its init stops before the first mount, so the
suite proves the box's pure parts and its refusal branch and leaves the boxed branch to a live check
in a pod running under that profile ([sandbox.md](sandbox.md#what-the-suite-proves)).

## Faking policy

Fake only what we do not control
([real-implementation-testing.md](../../docs/conventions/real-implementation-testing.md)). Both test
homes carry what that demands, and they are the **same image**: CI's Go stage runs the container the
local `go` toolchain sidecar runs, so tmux and git are present in both and the suite drives one tmux
version rather than two ([ci-gates.md](../../docs/operations/ci-gates.md)). Both are guarded: a
missing tmux fails the run rather than skipping it (`internal/tmuxtest`), and so does a missing git,
through the shared launch-folder fixture's runner (`internal/cwds`), while the two real-git
end-to-end tests beside it skip themselves. Where a fake of a controlled tool survives — the
advisory steps' subprocess runner, the `code` CLI — the interim floor holds: a change that composes
or parses that tool's CLI must probe the real binary ad hoc and shape its fixtures from captured
output, because imagined fixtures are how four tmux-class defects escaped to prod. Truly external
effects — the tunnel relay, anything off this pod — stay faked.

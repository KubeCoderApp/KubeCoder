# The shim in the worker's suite

The `claude` the worker's own tests drive is the shim, in five bindings — three around the headless
engine, one around each of the two packages whose readers parse Claude's artefacts, and one around
the interactive launch. Between them the engine and the launcher run against a real process on every
`go test ./...`, with no installed binary required: each consuming package builds
`cmd/claude-shim` as `claude` itself, lazily behind its own `TestMain`, and removes it afterwards.

One test puts a `claude` of its own on PATH instead. `internal/server/send_midturn_test.go` drives
an opted-in send over surface ③ into a real engine, which needs a turn still in flight to join, and
every shim turn ends on its `result` at once ([modes.md](modes.md)); its `claude` is a shell script
that emits nothing and copies stdin to a file until EOF, so the test reads the envelopes the engine
wrote. What the real binary does with such a message is the message captures'
([goldens.md](goldens.md)).

**The accepted risk.** The shim is a reimplementation, so a suite green against it is not evidence
about the real binary's behaviour. The operator ruled the risk of not exercising a real Claude
instance accepted but undesirable. Two things carry it: the shapes the shim emits are the real
binary's, captured rather than imagined ([goldens.md](goldens.md)), and `kubecoder@dev` keeps rolling
the real binary, so the interactive path stays exercised by use. `capture.sh` plus `provenance.json`
records which binary the goldens came from, and a standing chore on the issue tracker is what ties an
upstream bump to re-capturing them ([goldens.md](goldens.md#when-a-re-capture-is-owed)).

## Around the headless engine

**One script, shared.** `internal/headless/shimscript_test.go`'s `shimTurn` answers one turn by
running the shim in-process — no binary, no engine — driven with `buildArgv`'s *own* argv and its own
temporary `HOME`. One place produces a turn's stdout and every consumer takes its bytes from there:
the fake process the engine tests drive, the spawner-contract suite's scripted spawner, and the
reader-agreement test below. So what the engine is tested against in-process is what a real process
emits, and a worker-side argv change the shim has not been taught turns all of them red at once —
the shim exits 2 and emits nothing.

The edge-case engine tests stay hand-scripted deliberately: a cancel landing inside the spawn, an
orphaned turn, a torn line are interleavings a real process cannot be made to produce on demand.

**End to end.** `shimbinary_test.go` runs the real `Engine`, the real `osSpawn`, a real process, and
the worker's own condenser, turn tracker and transcript reader on the other end. The only wiring is
the built binary's directory on the **test process's** PATH — `exec.Command` resolves the bare
`claude` `buildArgv` emits against the parent's PATH, not the spawned environment's. A prompt crosses
stdin into the process and comes back as this turn's own answer, the session id the stream reported
drives the second turn's `--resume`, and the title is derived off the transcript that process wrote.
The raw stream over the same process frames each stdout line as the raw file holds it, the echoed
answer whole in one partial-message line, and resumes exactly at a middle frame's offset.

**The spawner contract.** `spawncontract_test.go` runs one scenario set against both implementations
of the spawn seam — the fake the engine tests drive, and `osSpawn` plus the binary. A property only
the fake has is a property `runTurn` must not rely on; a property only the real one has is a hole in
the fake. The scenarios are what `runTurn` takes for granted: whole ordered lines up to the terminal
result, a process that outlives that result until stdin is closed, a message written into that open
stdin answered by a turn of its own that opens on `system`/`init` — the worker's nudge rides it
([../sessions/headless-engine.md](../sessions/headless-engine.md)) — and a `Kill` that closes the line
stream. The scripted spawner answers a written message with `shimTurn`'s turn for it, less the hook
pair a process reports once, at session start. The teardown property is split in two — `CloseStdin` alone ends the process with a clean
`Wait`, `Kill` alone closes the line stream — because `runTurn`'s CloseStdin-then-Kill order races
SIGTERM against the exit, and the status that leaves behind is not the engine's business.

## The reader-agreement tests

Two tests anchor the shim to the binary it stands in for, by asserting that the worker's parsers
derive the same values from the shim's output as from the capture it replays. Both live inside the
reader's own package, because the parsers are unexported, and both import `claudeshim` test-only so
the import direction stays one-way.

- `internal/headless/claudeshim_test.go` runs the condenser and the turn tracker over the shim's
  stream and over the raw capture and compares condensed lines, event shape, the terminal result's
  position and the result text — the hook pair dropped from both sides, since which hooks fire is the
  runtime's business rather than the stream's. It also asserts the session id is *not* the capture's,
  so a replay that forgot to template cannot pass, and resolves `TranscriptTitler.Title` and
  `DeriveLastActivity` over the headless transcript the shim wrote.
- `internal/session/claudeshim_test.go` is the interactive twin. A SessionStart hook copies the
  status file out — the live one dies with the process — and `readClaudeActivity` matches it on its
  `sessionId` and judges it not working exactly as it judges the capture. `deriveTranscriptTitle`,
  the titler and `DeriveLastActivity` resolve the capture's own title and this run's stamps off the
  transcript.

## Around the interactive launch

`internal/setup/launch_real_test.go`'s `launchProbe` **is** the shim binary on the launched session's
PATH. This is the one place its interactive mode runs in the launch's real runtime — a login shell, a
tmux pane, the launcher's HOME override — on every dev run, and it is what holds the session up for
the tmux-side assertions, blocking on the pane's stdin as the real binary does.

PATH and `CLAUDE_SHIM_LOG` both reach the launch through the launch home's `~/.profile`, because the
launcher passes the pane nothing but a HOME override and the inner command is `bash -lc`, a login
shell reading `~/.profile` out of whatever HOME the launch delivered. A broken override therefore
surfaces as the probe never firing rather than as a silent pass. `CLAUDE_SHIM_LOG` names a **FIFO**,
which is what turns the handshake into a bounded blocking read: the log is opened once and each
record is one write, so the `start` line arrives whole the instant the shim starts and nothing polls
or sleeps for the launch to land ([introspection-log.md](introspection-log.md)).

Each of the package's three launch tests waits on that `start` line, and reads off it the exported
session name, the launch cwd, the HOME override, the argv and the session id — asserting `argv[0]` is
`claude` and the mode is `interactive`. The two that plant a hook also wait on a report: they install
the worker's **own** SessionStart hook script, pointed at an `httptest.Server` and registered through
the production `hookRegistration`, and assert what the shim really made that script POST — the fresh
launch its name, session id, cwd and an RFC3339 `lastActivityAt`; the resume launch the session id
the `--resume` argv named.

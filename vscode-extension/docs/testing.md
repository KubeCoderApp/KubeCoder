# Testing

A feature without a test is incomplete. Every `lib/` module carries full unit coverage, and
`extension.ts`'s wiring is driven under a permanent fake-host harness. What no suite here reaches is
host **behaviour** — that is [live-verification only](live-verification.md).

## Running

```bash
npm install                 # the devDependencies, tsc among them
npm test                    # pretest -> tsc -p ., then node --test over out/test/*.test.js
npm run typecheck           # tsc --noEmit over the generated contracts/ declarations
python3 tools/run_tests.py  # npm test as a pass/fail gate
```

`npm test` compiles before it runs and runs the compiled suite, so **what the tests exercise is the
tree the vsix carries** ([compile.md](compile.md)). Both it and `tools/run_tests.py` — the
deterministic pass/fail wrapper for humans, which shells to `npm test` and prints `GATE GREEN` /
`GATE RED` — need the install, because `tsc` comes out of `node_modules`. That is what this
component's `setup: cexec frontend npm install --no-audit` is for; `kc project test` does not run
`setup:` itself, so a clean checkout runs `kc project setup --project vscode-extension` first.

The pipeline gates on `kc project test --project vscode-extension`, which runs **both** steps: the
suite, then the typecheck. That second step proves nothing about this subproject's own code — its
input is the generated wire-contract declarations under `contracts/` and nothing else, and it is the
local half of the repo's contracts drift gate
([typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)).

Tests live under `test/` as `*.test.ts`, on Node's built-in runner with `node:test` and `node:assert`
— no test-framework dependency. There is one file per `lib/` module, plus `test/extension.test.ts`
over the `vscode`-importing half. `npm test` names `out/test/*.test.js` rather than the bare
directory, because the compiled fixtures under `out/test/support/` are not test files and a bare
`node --test` would run them as two empty ones.

The suite compiles under the same `strict` settings as the sources, and two rules come with that.
**Fixtures project off the generated declarations** — `Pick` / `Required` off `Environment`, never a
written-out literal type — so a contract rename reddens the tests too ([typing.md](typing.md)).
**A pin that deliberately passes a wrong-typed value is admitted at its call site**, through a named
local or a one-line helper, and never by widening the signature of the module under test: what those
pins prove is that a module degrades rather than coerces, and a widened signature would delete the
thing being proved.

## Pure modules — object literals in, values out

`lib/plan.ts`, `lib/terminal.ts`, `lib/title.ts` and `lib/warnings.ts` take plain data and return
plain data, so tests feed literals and assert on the result: no `vscode`, no `http`, no I/O — the
one function taking more than data is `followNotification`, driven against a stub `then`. Each
branch documented in the behaviour docs has a case here, success path and skip path both. What is
worth knowing beyond that is where an assertion is deliberately stricter than it looks:

- **`buildTerminalOptions` is asserted for the exact object shape**, not a subset. Two of its
  members are load-bearing *by their absence* — no `name`, no `strictEnv`
  ([panel-lifecycle.md](panel-lifecycle.md)) — and only an exact-shape assertion can fail when one
  reappears. It has caught drift in this object before; do not relax it.
- **`sessionNameOfTerminal` is driven against a fixture whose `name` is an already-changed tab
  title** while its `creationOptions` still carry the session. That is the exact state a live panel
  is in once Claude's OSC title reaches the tab, and it is the case a name-keyed guard could not
  survive.
- **`acceptsSignal` is a table**, and its verbatim-compare negatives (`WIN-A` and `' win-a'` must
  not match `win-a`) are what pin that the token is never normalised. `planOpen` then re-covers the
  same cases to prove **composition**: a malformed signal addressed to this window is still `null`,
  and an already-open session is still `null` when addressed here. The load-bearing negative is
  *differing id ⇒ null*; the load-bearing fail-open is *no minted id ⇒ opens everything*.
- **The title table is asserted as exact strings**, bracketed env-id suffix included, so a stray
  space or a doubled `" (Workspace)"` indicator fails rather than passing a looser `match`.
- **Descriptor argv is asserted verbatim** for every name shape the worker allocates, with each
  descriptor holding its own array — the name must never acquire a quoting layer.
- **The spinner's presentation is pinned as an exact object**, and beside it the two cases that
  decide its precedence: an environment carrying issues *and* a running setup shows the issues, and a
  recovery environment mid-setup still says Recovery mode. A presentation table that only covered the
  states in isolation would pass while the ordering collapsed.
- **The dialog copy carries negative assertions beside the exact strings.** The restart dialog's
  ruled bounds — no pending-change claim, no fix/enough promise, no headless-session warning — are
  asserted as absences, so a reworded dialog that drifts into a forbidden claim fails even after its
  exact-string assertion is updated.
- **`followNotification` is driven with a *rejecting* thenable, not only a resolving one**, and
  what the case asserts is that awaiting it **resolves**: with no rejection handler that await
  rejects instead, which is the unhandled rejection the un-awaited chain in `extension.ts` would
  produce. A resolving-thenable case alone cannot fail on it.
- **The "same issues after an accepted restart" case is not a duplicate-input test.** The bring-up a
  restart schedules rebuilds the issue list, so an unfixed condition comes back and the frames that
  follow routinely carry an identical list; the assertion pins that the presentation built from it is
  non-null and identical — the item keeps standing, and that is a correct state rather than a failed
  restart.

## The localhost-http fixture pattern

`lib/sessions.ts`, `lib/events.ts`, `lib/viewers.ts` and `lib/controller.ts` are driven against an
`http.createServer()` on an ephemeral port (`listen(0)`) per test, with a per-test handler scripting
the response and the server closed in a `finally` so the process exits cleanly. Every failure mode is
covered and every one resolves without throwing — to its empty value in the two quiet layers, to a
named failure outcome in `lib/controller.ts`.

Eight assertions carry more than they appear to:

- **The session read's empty cases assert the *silence*, not just the value.** `console.warn` is
  captured around each read, so the bare `{}` the surface actually sends is pinned at **zero**
  warnings and each malformed body at exactly one naming its cause. A value-only assertion passes
  either way, which is how a warning on every zero-session startup stayed invisible. The fake
  worker's no-sessions default is that same bare `{}`: a fixture answering `{"sessions": []}` would
  pin a body the surface never produces.
- **The controller timeout tests count the teardown, not the resolution.** A promise's `.then` runs
  once however many times `resolve()` is called, so a resolution count cannot fail on a missing
  single-settle guard. Both spy on `http.request`, emit the late `'error'` on the real
  `ClientRequest` themselves, and assert the request was destroyed exactly once.
- **The SSE declaration is asserted on the wire.** The handler records `req.url`, and the
  declaration must be present with an id, absent without, and **re-sent on a forced reconnect**.
  That last one has teeth: a declaration computed once outside the connect loop would pass on the
  first URL and fail on the second.
- **The teardown tests emit the late error themselves.** Whether `req.destroy()` emits a late
  `'error'` depends on how far the response got, so a server-driven drop cannot reliably produce
  one — tests that only script the server pass whether or not the `'error'` listeners survived. Two
  tests instead spy on `http.request` to capture the real `ClientRequest`, assert the listener is
  still attached after teardown, and **emit** on it: an `EventEmitter` with no `'error'` listener
  throws on `emit`, so a regression that detaches it fails loudly instead of passing by luck.
- **The controller base URL is asserted on the wire, trailing slash and all.** The origin is
  concatenated to the path raw, so a base URL ending in `/` must reach the server as
  `//environments/<env-id>`. The test scripts exactly that and asserts the request line the server
  saw, which is what fails if anything ever starts normalising the origin the pod was handed.
- **Two `409`s with different slugs are asserted as different outcomes.** The restart route answers
  `409` both on an env that is not running (`conflict`) and on a node that cannot admit it
  (`admission-blocked`), so a suite that only checked the status code would pass while discrimination
  collapsed. Each is asserted as a whole outcome object, slug included.
- **The viewer reporter's failure cases count `collect` calls, not warnings.** A refused connection
  must leave the heartbeat running, and since a repeated cause is warned only once, counting warn
  lines cannot tell "still reporting" from "stopped". A separate case asserts the memo *resets* on a
  clean report. The per-panel pid reads carry the same shape of teeth: one that never settles and one
  that rejects are both asserted to leave the other panels' pids in the payload, because a joined
  read would have silenced the whole window — the exact state the worker reads as a departed viewer.
- **The window probe is driven against every way a call can fail to answer.** `windowProbe` is run
  against a call that never answers, one that answers late, one that answers, one that rejects and
  one that throws. The reporter is asserted to post nothing for a window that has never answered,
  to claim on a late answer and stop claiming once the horizon passes without one — a rejection
  refreshing nothing — and to send one call for reports that join it. A throttled window — the
  heartbeat, the deadline, the horizon and a once-a-minute wake-up scaled down 200 times — is run
  past the horizon plus the grace, and its reports are asserted always to land within the worker's
  grace of each other. The wiring test pins the probe's command, key and value,
  and holds the call open through the fake host's `executeCommandAnswer`, which answers one call
  while the same command answers every other caller: a held probe sends no report and no second
  call, and the reports go out on its answer.
- **The once-per-panel read is counted, not inferred.** A payload cannot show how many times a panel
  was read, so the counting is explicit on both sides: a thenable that tallies its own subscriptions
  pins one across many heartbeats, a closing panel pins that its read is dropped with it, and a pid
  arriving after a report gave up pins that the next report still claims it. The fake host counts the
  same thing one level up — `Terminal.processId` is a counting getter, so the wiring test asserts a
  panel is read **once** however many reports name it, which is what catches a key that is not stable
  across collects. A panel wanting the "never answers" case scripts its `processId` before the panel
  exists rather than reassigning it after a read.

Around those, each teardown entry point (clean `end`, non-200, abrupt mid-stream drop) is asserted
to schedule **exactly one** reconnect, plus `stop()` racing a teardown in flight. Backoff overrides
keep the timings small.

## The real-directory fixture pattern

`test/envname.test.ts` drives `lib/envname.ts` against a real `fs.mkdtempSync` directory per test,
removed in a `finally`. The helper writes the name **the way the worker does** — write
`env-name.tmp`, then rename over `env-name` — so the read is exercised against the file the writer
actually leaves behind rather than one the test shaped to suit it.

`console.warn` is captured around the deliberate failure paths, which keeps the output clean and
makes "did it log the cause" assertable — including the inverse for this module's deliberate
silence, an absent file. The non-`ENOENT` degradation is provoked with an `EISDIR`, which needs no
permission games.

## The `extension.ts` wiring harness

`extension.ts` is the half where the guarantees are wiring-shaped: that activation never throws
whatever the stream delivers, that the restarting spinner is never left standing, that the
notification fires with the issue list it announces and never twice, that a palette entry reaches the
host call it is meant to and a frame the branch it is meant to. `test/support/harness.ts` makes those
assertions rather than claims. `withHarness` starts two real `http.createServer()` servers — the
worker's localhost surface and the controller's — loads a fresh copy of `extension.ts` and runs the
real `activate()` against the fake host in `test/support/fake-vscode.ts`.

The fake controller serves the state route the way the real one does: a snapshot frame on connect,
then whatever a test pushes — and a pushed frame becomes the state a *later* connection opens on, so
a reconnect finds the truth rather than replaying a log. That is what lets the suite script the
window that attaches mid-setup, the entry that lands long after activation, and the restart's own
consequences as separate stories. `pushOnRestart` delivers what a restart does to the environment as
a **frame**, not as the POST's answer, which is how production behaves.

Every other controller request lands in `otherRequests` and is answered `404`. Asserting that list
empty is the pin that no one-shot state read creeps back beside the stream.

Four properties of it are deliberate:

- **The fake host is a recorder, not a simulator.** Every host call is captured as plain data and
  every value handed back is scripted by the test, so an assertion says what the extension **asked
  the host for** — never what the host did with it. A test can also make the fake **act** where a
  real window would: `addForeignTerminal` and `addSessionTerminal` put a terminal the extension
  never created into the live set, and `onCreateTerminal` runs a test's own reaction the moment a
  create is recorded. Those drive the extension rather than answering it, and what they inject is
  still the test's script rather than a host's behaviour. Whether a task terminal outlives its
  command, whether a tab closes when its process exits, whether a real `Terminal` hands the
  injected `env` back: none of that is reachable from here, and all of it stays in
  [live-verification.md](live-verification.md). The fake's `executeTask` resolving unconditionally is
  correct for a recorder, and is exactly why a green gate says nothing about the host states that
  page names.
- **`lib/` is not stubbed.** The HTTP-backed reads and the env-name seed read run their real
  implementations, against the real servers and a real directory, which is what makes this a wiring
  harness rather than a second unit suite. Exactly two production locations are stood in for,
  because no test can use either: the worker's **port** (44556 is held by the live worker inside a
  dev pod, so no test can bind it) and the **directory the title's seed is read from**
  (`/run/kubecoder` holds the running pod's own name whenever the suite runs inside a KubeCoder
  environment, and no test may read or write it). Both are stood in for the same way: the stand-in
  **records what `extension.ts` passed and then rewrites it**, and the suite asserts the recording,
  so the production location is pinned rather than bypassed. For the port that recording is the
  options each `lib/` call was handed — host, port, both paths and the timeout. For the seed it is
  the directory: one test asserts the activation seed reached `readEnvName` with `/run/kubecoder`,
  and with that one entry alone, since this is the extension's only env-name read. The rewrite
  points the real read at a path the test owns, defaulting to one that does not exist so the seeded
  name is the unset state unless a test supplies a directory of its own; `lib/envname`'s own unit
  test pins that literal beside the file name it composes with. The controller needs no stand-in;
  its origin already comes from the environment.
- **The substitution is scoped to `extension.ts`'s own requires.** A `Module._load` hook keyed on the
  requiring file supplies `vscode` and those two modules to `extension.ts` alone, so a `lib/` module
  requiring the same name still gets the real one — and no test framework or runtime dependency is
  needed to do it. What the hook compares are resolved absolute filenames, which is why the compiled
  tree has to mirror the sources ([compile.md](compile.md)).
- **Each harness owns its copy of the module.** `extension.ts` holds activation state at module
  scope, so the copy is dropped from `require.cache` on close; close also disposes the subscriptions,
  restores `process.env` and `console.warn`, and closes both servers. A **failed** start closes them
  too: two listening servers under a runner with no default timeout would otherwise hang the run on a
  broken `extension.ts` rather than reddening it.

The two module-level in-flight guards are pinned by **racing** them — the harness holds the worker's
session read and the controller's restart answer open on a delay, which is what puts a second
invocation inside a running flow. `openPanel`'s own re-read takes a different seam, because nothing
in production provokes the interleaving it answers: the planners dedupe against the same identity
list before it, the attach never reaches it for a session that already has a panel, and nothing
between that snapshot and the create is async ([panel-lifecycle.md](panel-lifecycle.md)). So the
test scripts the **host** rather than the extension — `onCreateTerminal` is a one-shot reaction the
fake runs the moment it records a create, and it puts a panel carrying a planned session's identity
into the live set, which is the window that guard is there for. What the re-run assertions pin,
separately, is the planners' dedup reaching the create path through the real command.

## What "covered" means

A change is covered when each new branch of decision logic has a test for the success path **and**
the skip/failure/fallback path, and every read-failure mode resolves to its empty value without
throwing.

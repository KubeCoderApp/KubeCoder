# Testing

A feature without a test is incomplete. Every `lib/` module carries full unit coverage; the
host-bound wiring is [live-verification only](live-verification.md).

## Running

```bash
npm test                    # node --test over test/*.test.js
python3 tools/run_tests.py  # the same thing as a pass/fail gate
```

`tools/run_tests.py` is a deterministic pass/fail wrapper for humans (the pipeline gates on
`kc project test --project vscode-extension`, which runs the same `npm test`); it shells to
`npm test` and prints `GATE GREEN` / `GATE RED`. **Neither needs an install step** — the tested modules are
dependency-free, which is the practical payoff of the zero-runtime-dependency rule.

Tests live under `test/` as `*.test.js`, one file per `lib/` module, on Node's built-in runner with
`node:test` and `node:assert` — no test-framework dependency. `extension.js` has no test file by
construction: it is the `vscode`-importing half, and everything in it that could be tested has been
moved into `lib/`.

## Pure modules — object literals in, values out

`lib/plan.js`, `lib/terminal.js`, `lib/title.js` and `lib/warnings.js` take plain data and return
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
- **The sync-flow table's negatives pin the dialog ceiling.** `afterSyncOutcome` after a
  `partial-sync` or `full-sync` is asserted to route a `restart-required` problem to failure,
  never to the second dialog — the mode gate, not only the controller's safe-sync-only
  refuse-gate, is what makes "no third dialog" structural. Every row also asserts the returned
  presentation is the warning one, so no terminated branch can leave the item spinning.
- **The dialog copy carries negative assertions beside the exact strings.** The first dialog's
  ruled bounds — no pending-change claim, no restart-needed-or-not claim, no fix/enough promise,
  no headless-session warning — are asserted as absences, so a reworded dialog that drifts into a
  forbidden claim fails even after its exact-string assertion is updated.
- **`followNotification` is driven with a *rejecting* thenable, not only a resolving one**, and
  what the case asserts is that awaiting it **resolves**: with no rejection handler that await
  rejects instead, which is the unhandled rejection the un-awaited chain in `extension.js` would
  produce. A resolving-thenable case alone cannot fail on it.
- **The "same issues after a successful sync" case is not a duplicate-input test.** A sync clears
  no issue, so the post-sync re-read routinely returns the identical list; the assertion pins that
  the rebuilt presentation is non-null and identical — the item keeps standing, and that is the
  correct post-sync state rather than a failed one.

## The localhost-http fixture pattern

`lib/sessions.js`, `lib/events.js` and `lib/controller.js` are driven against an
`http.createServer()` on an ephemeral port (`listen(0)`) per test, with a per-test handler scripting
the response and the server closed in a `finally` so the process exits cleanly. Every failure mode is
covered and every one resolves without throwing — to its empty value in the two quiet layers, to a
named failure outcome in `lib/controller.js`.

Five assertions carry more than they appear to:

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
- **Two `409`s with different slugs are asserted as different outcomes.** The sync route answers
  `409` on the restart refusal and on an env that is not running, so a suite that only checked the
  status code would pass while discrimination collapsed. Each is asserted as a whole outcome object,
  slug included.

Around those, each teardown entry point (clean `end`, non-200, abrupt mid-stream drop) is asserted
to schedule **exactly one** reconnect, plus `stop()` racing a teardown in flight. Backoff overrides
keep the timings small.

## The real-directory fixture pattern

`test/envname.test.js` drives `lib/envname.js` against a real `fs.mkdtempSync` directory per test,
removed in a `finally`. The helper writes the name **the way the worker does** — write
`env-name.tmp`, then rename over `env-name` — so the tests exercise the real event sequence; a
filter that only worked against one-shot writes would pass a simpler fixture and fail in the pod.
The end-to-end watch case fires twice, so a one-shot watcher fails.

`console.warn` is captured around the deliberate failure paths, which keeps the output clean and
makes "did it log the cause" assertable — including the inverse for the one deliberate silence, an
absent file. The non-`ENOENT` degradation is provoked with an `EISDIR`, which needs no permission
games.

## What "covered" means

A change is covered when each new branch of decision logic has a test for the success path **and**
the skip/failure/fallback path, and every read-failure mode resolves to its empty value without
throwing.

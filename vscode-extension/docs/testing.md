# Testing

A feature without a test is incomplete. The two `vscode`-free modules carry full unit
coverage; the host-bound wiring is live-verification only.

## Layout

Tests live under `test/` as `*.test.js`, one file per `lib/` module, and run via Node's
built-in test runner — no test-framework dependency:

```bash
npm test     # node --test  (runs test/*.test.js)
```

- `test/plan.test.js` — covers the pure `lib/plan.js` planner (`planRestore` and `planOpen`).
- `test/sessions.test.js` — covers the quiet-failure `lib/sessions.js` one-shot read layer.
- `test/events.test.js` — covers the long-lived `lib/events.js` open-session SSE consumer.
- `test/terminal.test.js` — covers the pure `lib/terminal.js` options builder (the
  `isTransient` opt-out, no injected `env` block, the exact returned shape).
- `test/window.test.js` — covers `lib/window.js`: the minted token is non-empty and
  collision-free, and the subscribe path declares it (percent-encoded) or declares nothing at
  all when the window has no id.

Each test uses `node:test` (`test()`) and `node:assert`.

## Pure-module pattern (`lib/plan.js`, `lib/terminal.js`)

The planner takes plain data — a SessionView array, workspace-folder path strings, and
already-open terminal names — and returns the ordered panel descriptors. Tests feed plain
object literals and assert on the returned list: no `vscode`, no `http`, no I/O. Coverage:

- running-only filter; malformed-skip (missing/empty name or cwd);
- the interactive-only `mode` filter: a headless session yields no panel; an all-headless list
  yields `[]`; a mixed list yields the interactive panels only, with `takeFocus` on the first
  **interactive** session even when a headless name sorts ahead of it (the focus-steal
  regression); an interactive-only list is byte-identical to the pre-filter output (inertness);
  and an absent/unrecognised `mode` is kept (fail-open). Fixtures carry `mode` so they model the
  required-on-the-wire shape rather than leaning on the fail-open fallback;
- cwd-scoping: equal-match, nested-match, longest-match among overlapping folders, the
  prefix-but-not-path-boundary negative (`/work/a` must not own `/work/ab`), and
  no-folders-opens-all (empty array and `undefined` behave identically);
- numeric-aware ordering (`claude` < `claude-2` < `claude-10`);
- already-open dedupe; the `takeFocus` index-0 flag and the `exec kc session attach <name>`
  command string; and the empty-result case.

`planOpen` (the live SSE decision) is covered in the same file: a well-formed signal yields a
descriptor with the right command and `takeFocus: false`; a missing/empty `name` or `cwd`
yields `null`; an already-open name yields `null` (name-keyed dedup); a cwd outside any folder
still yields a descriptor (proving **no** folder scoping, C4); and `takeFocus` is false even for
the first/only signal (no index-0 exception, C1).

The **window-id routing** is covered in the same file. `acceptsSignal` is asserted as a table —
absent, empty, matching, differing, both-empty, and a non-string id on either side — with the
verbatim-compare negatives (`WIN-A` and `' win-a'` must not match `win-a`) pinning that the token
is never normalised. `planOpen` then covers the same cases end to end and, crucially, their
**composition**: a malformed signal addressed to this window is still `null`, an already-open name
addressed to this window is still `null`, and a matching signal outside every folder still opens
without focus. The load-bearing negative is *differing id ⇒ null*; the load-bearing fail-open is
*no minted id ⇒ opens everything*, which is what keeps a window whose injection failed from
silently opening nothing.

`lib/terminal.js` follows the same pattern: `buildTerminalOptions(panel, iconPath)` takes
plain inputs and returns the plain options object, asserted for `isTransient: true`, the
passed-through `iconPath`, no injected `env` block (EX-10), and the exact shape.

## Localhost-http fixture pattern (`lib/sessions.js`)

The read layer is driven against an `http.createServer()` started on an ephemeral port
(`listen(0)`) per test, with a per-test handler scripting the response; the server is closed
in a `finally` so the process exits cleanly. Coverage — all resolve to `[]` with no throw:

- 200 happy path (array returned unchanged); 200 empty list;
- non-200 status; invalid/non-JSON body; missing/non-array `sessions`;
- connection refused (bind then close to get a dead port, no listener);
- timeout (slow handler past `timeoutMs`) — asserts the promise resolves to `[]` and
  **exactly once**, so the timeout-driven socket destroy's late event is a no-op.

`test/events.test.js` drives the SSE consumer against the same `http.createServer().listen(0)`
fixture, with the handler writing the `text/event-stream` 200 + flushing headers, then scripting
`data:`/`: keepalive` frames. Coverage: a happy `data:` frame delivers `{name,cwd}`; a `:`
keepalive comment is ignored and the stream keeps consuming; a frame split across two chunks is
reassembled; a malformed/non-JSON or missing-cwd frame is dropped without throwing and a later
good frame still delivers; the consumer reconnects after the server drops the stream (a
connection counter in the handler proves a second connect); connection-refused at start does not
throw and a later successful connect still delivers; and `stop()` halts the reconnect loop and
tears down cleanly (no reconnect after stop, idempotent, process exits). Backoff overrides keep
the timings small.

The **window-id** half of that file drives both directions over the same fixture. Inbound: a frame
carrying `windowId` delivers it to the callback (the projection in `dispatchEvent` is explicit, so
this is the line that would silently drop it), a frame **without** it still projects the unchanged
`{name,cwd}` object with no `windowId` key, and a non-string/empty one is dropped rather than
coerced — not coercing is what stops a stringified `42` matching a window that minted `"42"`.
Outbound: the handler records `req.url`, so the declaration is asserted **on the wire** — present
when the window has an id, **absent** when it does not, and re-sent on a forced reconnect. That
last assertion is the one with teeth: a declaration computed once outside the connect loop would
pass on the first URL and fail on the second.

The **teardown** half of that file needs one thing the fixture pattern cannot give it. Whether
`req.destroy()` actually emits a late `'error'` depends on how far the response got, so a
server-driven drop cannot reliably produce one — tests that only script the server pass whether or
not the `'error'` listeners survive the destroy. Those two tests instead spy on `http.request` to
capture the real `ClientRequest`/`IncomingMessage`, assert the `'error'` listener is still attached
after teardown, and **emit** the late error on it: an `EventEmitter` with no `'error'` listener
throws on `emit`, so a regression that detaches it fails loudly instead of passing by luck. Around
them sit end-to-end tests that each teardown entry point — clean stream `end`, non-200, abrupt
mid-stream drop — schedules **exactly one** reconnect, plus `stop()` racing a teardown-in-flight.

## What "covered" means

A change is covered when each new branch of decision logic has a test (success **and** the
skip/failure/fallback path) and every read-failure mode resolves to `[]` without throwing.

## Validation boundary (LV-03)

The VS Code-host-bound behaviour — real `createTerminal`, the sparkle icon, focus over the
tunnel, `sendText` execution, and the serialization/re-read idempotency under a live reload —
**cannot** be validated under `node --test`. It is live-verification only (LV-03) and
requires the operator's live-cluster validation. Do not claim it as sandbox-verified.

The **window-id routing has its own residual (LV-01)**: the unit tests cover the predicate, the
frame projection and the declaration, but **not** the premises underneath them — that each window
runs its own extension host, and that the `KUBECODER_VSCODE_WINDOW_ID` it injects reaches *only*
that window's terminals across a shared remote tunnel. Nothing in this repo can assert either. The
operator's live check has three legs — echo the variable in two windows (different values), create
**and** reconnect from one window (reconnect goes through a different worker emitter, so a
create-only check leaves it unverified), and re-run from a terminal that predates a window reload.
The reload leg is where the behaviour is genuinely open: `EnvironmentVariableCollection` applies to
newly created terminals, so whether a revived terminal carries the previous activation's id or none
is runtime behaviour to be observed rather than predicted. Both outcomes are fail-open — see
[restore-flow.md](restore-flow.md) for what each one looks like.

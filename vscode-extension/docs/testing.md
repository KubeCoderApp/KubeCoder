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
- `test/terminal.test.js` — covers the pure `lib/terminal.js` module: the options builder (the
  `isTransient` opt-out, the injected dedup identity, the exact returned shape) and the
  read-back of that identity off a live terminal.
- `test/window.test.js` — covers `lib/window.js`: the minted token is non-empty and
  collision-free, and the subscribe path declares it (percent-encoded) or declares nothing at
  all when the window has no id.
- `test/title.test.js` — covers the pure `lib/title.js` composition of
  `${kubecoderRootName}`: the operator's four-row rendering table plus the edges it does not
  reach.
- `test/envname.test.js` — covers `lib/envname.js`: the display-name read semantics and the
  directory watch, driven against a real temporary directory.

Each test uses `node:test` (`test()`) and `node:assert`.

## Pure-module pattern (`lib/plan.js`, `lib/terminal.js`, `lib/title.js`)

The planner takes plain data — a SessionView array, workspace-folder path strings, and the
session names the already-open **panels** are attached to — and returns the ordered panel
descriptors. That third input is an identity list, not a list of terminal names: the caller
reads each entry off a terminal's injected env (`sessionNameOfTerminal`) and drops the
terminals this extension did not create, so foreign terminals never enter it. Tests feed plain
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
- already-open dedupe against the identity list, including that a session absent from it opens
  whatever else is open, that a near-miss does not count (the compare stays verbatim), and that
  numeric ordering and the index-0 focus rule survive a dedup skip;
- the `takeFocus` index-0 flag and the launch fields — `shellPath: "kc"` plus a
  `["session", "attach", <name>]` argv whose third element is the session name **verbatim**, for
  every name shape the worker allocates, each descriptor holding its own array and none carrying
  a `command` string; and the empty-result case.

`planOpen` (the live SSE decision) is covered in the same file: a well-formed signal yields a
descriptor with the same launch fields and `takeFocus: false`; a missing/empty `name` or `cwd`
yields `null`; a session already carried by an open panel yields `null` (identity-keyed dedup,
and an empty list — every open terminal foreign — opens it); a cwd outside any folder
still yields a descriptor (proving **no** folder scoping, C4); and `takeFocus` is false even for
the first/only signal (no index-0 exception, C1).

The **window-id routing** is covered in the same file. `acceptsSignal` is asserted as a table —
absent, empty, matching, differing, both-empty, and a non-string id on either side — with the
verbatim-compare negatives (`WIN-A` and `' win-a'` must not match `win-a`) pinning that the token
is never normalised. `planOpen` then covers the same cases end to end and, crucially, their
**composition**: a malformed signal addressed to this window is still `null`, a session already
carried by an open panel is still `null` when addressed to this window, and a matching signal
outside every folder still opens
without focus. The load-bearing negative is *differing id ⇒ null*; the load-bearing fail-open is
*no minted id ⇒ opens everything*, which is what keeps a window whose injection failed from
silently opening nothing.

`lib/terminal.js` follows the same pattern, and covers both halves of the panel identity.
`buildTerminalOptions(panel, iconPath)` takes plain inputs and returns the plain options
object, asserted for `isTransient: true`, the passed-through `iconPath`, the passed-through
`shellPath` / `shellArgs`, the injected `KUBECODER_VSCODE_SESSION_NAME` entry, and the **exact
shape** — an exact-shape assertion is what has caught drift in this object before, so it stays
exact rather than relaxing to a subset check. Two of its members are load-bearing by their
**absence**: no `name`, which is what would pin a static tab title and suppress Claude Code's
OSC title, and no `strictEnv`, which would make `env` replace the inherited environment instead
of layering over it and so suppress the injected window id. `sessionNameOfTerminal(terminal)` is then asserted against terminal-shaped fixtures: the
round trip (what the builder injects is what the reader recovers), and — the load-bearing one —
a fixture whose `name` is an *already-changed* tab title while its `creationOptions` still carry
the session, which is the exact state a panel is in once Claude's OSC title reaches the tab. Every
foreign-terminal shape (no options, no `env`, an `env` without the key, a pty terminal, degenerate
input) reads as `''`, and a non-string value reads as absent rather than being coerced.

**On "EX-10 / no-injected-env":** an earlier revision of this doc and of `test/terminal.test.js`
cited that as a standing prohibition on injecting terminal environment. It never was one. EX-10
is slice 037's *scoping* constraint — "preserve all other behaviour" — and that slice injected no
`env` because it was deliberately changing nothing else, not because injecting `env` was
forbidden. No decision prohibits it, which is what leaves the dedup identity free to live there.

`lib/title.js` follows it too, which is the whole reason the window shape is reduced to plain
data (`folderName`, `{scheme, path}`) in `extension.js` before it crosses the seam. The four
rows of the operator's rendering table are asserted as **exact strings** — the bracketed
env-id suffix included — so a stray space or a doubled indicator fails rather than passing a
looser `match`. The load-bearing negative is *workspace open **with** a display name*: the
`" (Workspace)"` indicator must not survive, which is the one thing the table was written to
settle. Around them sit the edges the table does not cover: an empty window renders the suffix
alone (no leading space), a whitespace-only display name falls back rather than blanking the
label, a missing env-id drops the suffix instead of rendering `undefined`, a name's own spaces
and brackets survive verbatim, and an untitled workspace renders `Untitled (Workspace)` rather
than its timestamp.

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

## Real-directory fixture pattern (`lib/envname.js`)

The env-name layer is driven against a real `fs.mkdtempSync` directory per test, removed in a
`finally`. The helper that writes the name does it **the way the worker does** — write
`env-name.tmp`, then rename over `env-name` — so the tests exercise the real event sequence
rather than a simplified single write; a filter that only worked against one-shot writes would
pass a simpler fixture and fail in the pod. `console.warn` is captured around the deliberate
failure paths, which both keeps the output clean and makes "did it log the cause" assertable.

Coverage — the read: an absent file returns `''` **and stays silent** (it is the state every
unnamed environment is in, so a warning there would fire on every read); the trailing newline
is trimmed, and exactly one, so a name ending in a blank line keeps it; spaces and brackets
survive verbatim; an absent *directory* degrades like an absent file; and a non-`ENOENT`
failure (an `EISDIR`, which needs no permission games to provoke) degrades identically **and**
logs its cause once.

Coverage — the watch: `isEnvNameEvent` is asserted as a table, with `env-name.tmp` rejected —
that is the filter that stops the title re-rendering off the half-written temp file the atomic
write exists to hide — and a null filename accepted, since a platform that cannot say which
entry changed should re-read rather than miss a rename. End to end, a real tmp-then-rename
write fires the callback and a re-read from inside it sees the new name (twice, so a
one-shot watcher fails), clearing the name fires too, and a watch that cannot be established
logs and returns a closeable no-op whose `close()` is idempotent instead of throwing.

## What "covered" means

A change is covered when each new branch of decision logic has a test (success **and** the
skip/failure/fallback path) and every read-failure mode resolves to `[]` without throwing.

## Validation boundary (LV-03)

The VS Code-host-bound behaviour — real `createTerminal`, the sparkle icon, focus over the
tunnel, the `shellPath` launch actually starting `kc session attach`, and the
serialization/re-read idempotency under a live reload — **cannot** be validated under
`node --test`. It is live-verification only (LV-03) and requires the operator's live-cluster
validation. Do not claim it as sandbox-verified.

The **panel identity has a residual in the same class.** The unit tests pin the builder, the
reader and the round trip against terminal-shaped fixtures, but one link sits inside the VS Code
host: that a real `createTerminal` **exposes the injected `env` back through
`Terminal.creationOptions`**, unchanged. The typings document `creationOptions` as the options
as originally passed; that the running workbench honours that for the `env` block specifically is
host behaviour, and no fake `Terminal` can establish it. The operator's live check is one pass:
open a session panel, then re-run `kubecoder.restoreSessions` — exactly one panel per session
must remain, with no second panel and no second tmux client attached. A regression here is
visible as the duplicate panel, not as an error.

The re-run exercises the read-back on its own, so the check does not depend on the tab having
been retitled. It should nonetheless be run against a **retitled** tab, and that is now simply
the normal state: the panels carry no `name`, so a live tab takes Claude's title as soon as
Claude sets one. A retitled tab is the case the old name-keyed guard could not survive, so it is
the state worth checking in — it just is not what makes the mechanism observable.

The **panel launch model (D169) has a residual of its own.** The unit tests pin the descriptor
and the options object; everything downstream of `createTerminal` belongs to the host. Four
things are observation-only:

- the tab **follows Claude Code's live title**, and keeps updating as Claude changes it. That a
  nameless tab renders the OSC title at all is operator-attested on a live env, not derivable
  from this repo;
- opening session panels leaves **no `kc session attach` line in `~/.bash_history`** — read the
  file after a panel opens, rather than trusting the visible scrollback;
- what the panel does when attach exits **non-zero**. Exit `3` (the session never appeared inside
  the 10s poll window) is the reachable one, and its stderr line must still be readable. Nothing
  in the launch change should move this — `exec` already made attach the terminal's process, so
  the exit status and the stderr path are what they were — so a difference from the previous
  behaviour is a surprise to investigate, not an expected outcome;
- that a launch failure is **visible**. `kc` not resolving off `PATH` should be unreachable (the
  pod spec sets it), but if the executable cannot be launched the panel must say so rather than
  sitting there empty.

The **window title has a residual in the same class.** `lib/title.js` pins every rendered
string and `lib/envname.js` pins the read and the watch, but three things sit entirely inside
the VS Code host and **cannot** be asserted under `node --test`:

- that the workbench **accepts** `registerWindowTitleVariable` at all — it is an undocumented
  workbench command with no stability contract, so its continued existence is checked by
  running it, not by a type or a test;
- that `${kubecoderRootName}` **resolves** inside a real `window.title` template, rendering the
  composed value rather than an empty segment or the literal `${kubecoderRootName}`;
- that a live `kc env rename` **re-renders the title with no window reload** — the reactive
  half of the context-key mechanism. The unit tests prove the watch fires and the re-read sees
  the new name; that the workbench then repaints the title bar is the host's behaviour.

The operator's live check is one pass: open a window on a named env and on an unnamed one and
compare the titles against the rendering table, then `kc env rename` the live env and watch the
title change without touching the window.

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

# The live open-session consumer (D103)

The [boot restore](restore-flow.md) only covers sessions present at startup. A session created
**after** it — from Telegram, or from the in-pod connect CLI — opens immediately because activation
also starts a **long-lived consumer** of the worker's unauthenticated localhost SSE channel
`GET http://127.0.0.1:44556/local/sessions/events` (D071). It sends **no** bearer token: the
loopback bind excludes off-pod callers, not co-pod ones, exactly like the `GET /local/sessions` read.

## Reading the stream

`lib/events.ts` holds **one** reconnecting stream reader, `startSseConsumer`, and both of the
extension's long-lived streams are a thin projection over it — this one and the controller's
[pushed environment state](environment-warnings.md#one-stream-and-no-read-beside-it). The reader owns
the transport and the framing and knows nothing about what a frame means: it hands each well-formed
`data:` frame's decoded JSON to a per-channel `onFrame`, and carries a `label` naming the channel in
its dropped-frame warnings so a garbled stream is attributable. Frame validation is per channel,
deliberately — the `name`/`cwd` check below is open-session-specific and would reject an environment.

**How a connection is dialled is the caller's, not the reader's.** The two streams differ in exactly
that — this one is a bare host/port/path with no headers, the controller's is an authenticated call
on an origin read from the pod's environment — so the reader takes an `openRequest` factory it calls
afresh on every reconnect, and defaults to the loopback dial when none is passed. Building a request
is the one part of a connect that can fail synchronously (Node validates the origin, the scheme and
every header value); a factory that throws is absorbed as one more retryable drop rather than thrown
at the caller.

`startOpenSessionConsumer` consumes the byte stream over `node:http` with no SSE dependency:

- It buffers across TCP chunks and splits on `\n`, so a `data:` frame split mid-line is reassembled;
  a blank line dispatches the accumulated payload.
- It **ignores `:`-prefixed comment lines**. The worker sends a `: keepalive` comment every 20s, and
  a keepalive-only idle stream is a healthy state, not a drop.
- Each `data:` frame is a JSON object carrying `name`, `cwd`, and two optional ids, `windowId` and
  `launchId`. A malformed, non-JSON, or missing-`name`/`cwd` frame is dropped quietly with a single
  `console.warn` and the stream keeps running.

The projection out of `dispatchEvent` is **explicit**, which is the line that would silently drop
either id if it regressed. Both are carried on the same terms: a non-string or empty value is dropped
rather than coerced — coercing is what would let a stringified `42` match a window that minted `"42"`.

## The decision — `planOpen`

A frame carrying a `launchId` this window minted is answered first and never reaches `planOpen`: it
is a panel this window already opened reporting which session it landed on, so the name is recorded
against that panel and nothing is opened ([launch-id-channel.md](launch-id-channel.md)).

For every other signal, `extension.ts` reads the session names the live panels are attached to
and calls the pure `planOpen`, then `openPanel` on its result. `planOpen` reuses the restore flow's
well-formed check, identity-keyed dedup, and descriptor shape, but deliberately differs on two
points:

- **No focus.** `takeFocus` is **always** false here — no index-0 exception. An async
  Telegram-created session must not yank focus from whatever the operator is doing; revealing the
  panel still makes it appear immediately.
- **No folder scoping.** `planRestore` drops a session not owned by a window folder; `planOpen` does
  not apply that step at all, so a cross-folder open from the picker's Reconnect tab — whose cwd may
  be outside every window folder — opens in the carried cwd. `planOpen` is never even handed
  `workspaceFolders`.

The [window-id routing](window-routing.md) check **composes** with both rather than replacing them:
a malformed signal is still skipped, and an accepted signal is still deduped by name.

The startup restore and this consumer are complementary, and a session present right at boot is
**not** double-opened: `planOpen` dedupes on the open panels' identities and `openPanel` re-reads the
same list before creating.

**No `mode` filter is needed here.** The signal is emitted only by the interactive session manager's
start/open path — the headless engine emits no open-session signal at all — so a headless session
can never arrive, and the frame carries no `mode` field by design.

## Resilience and teardown

The consumer is long-lived and starts during pod bring-up, so it tolerates the worker not being
ready yet and the stream ending:

- It **never throws** to the caller. If the worker is not yet serving (ECONNREFUSED) at start, or
  the stream ends or errors later, it **reconnects indefinitely with capped exponential backoff** —
  floor 500ms, doubling to a 5s cap. "Capped" is the interval, not a give-up: it keeps trying for
  the life of the window. A successful 200 counts as connected (the worker flushes headers before
  any data) and **resets the backoff to the floor**.
- It is **cancellable.** A consumer is a disposable whose `stop()` halts the reconnect timer and
  aborts/destroys the in-flight request and socket. `extension.ts` registers each in
  `context.subscriptions` **and** stops it in `deactivate`, so it is torn down cleanly even if
  the host skips one of the two — nothing leaks and no late callback fires after stop.

Both properties are the reader's, so they hold for the controller's pushed env-state stream
unchanged — including that a drop delivers nothing at all, which is what lets the window keep what it
last knew rather than reading a disconnect as an empty environment
([environment-warnings.md](environment-warnings.md#one-stream-and-no-read-beside-it)).

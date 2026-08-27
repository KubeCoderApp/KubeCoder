// vscode-free, long-lived consumers of the two SSE streams this extension holds open,
// over Node's built-in http module only (no global fetch assumption, no SSE dependency).
// One reconnecting stream reader, startSseConsumer, parses the byte stream and hands
// each well-formed `data:` frame's decoded JSON to a per-channel projection; the two
// channels are:
//
//   - GET /local/sessions/events — the worker's unauthenticated localhost open-session
//     channel (D071, D103, slice 047), projected into {name, cwd, windowId?, launchId?}
//     signal objects.
//   - GET /environments/{envId}/state — the controller's pushed environment state
//     (slice 164), each frame the whole `Environment`.
//
// The two are dialled differently and that difference does not live here: the loopback
// channel is a bare host/port/path with no headers, while the controller's is an
// authenticated call on an origin read from the pod's environment, so its request is
// built by lib/controller.ts and handed in as `openRequest`.
//
// The subscribing window DECLARES its own id by dialling a path that carries
// `?windowId=<id>` (built by lib/window.ts, slice 071 R1). Nothing here knows about
// that — the declaration rides in the `path` option, and because connect() rebuilds
// the request on every reconnect it is re-declared for the life of the window.
//
// Both servers write the 200 + text/event-stream headers and flush IMMEDIATELY on
// connect, before any data — so a successful 200 response counts as "connected"
// and resets the backoff. A stream then sends `: keepalive\n\n` comment lines
// every 20s; the parser ignores `:`-prefixed comment lines and a keepalive-only
// idle stream (no `data:` frames for a long time) is a healthy state, NOT a drop.
//
// Resilience (EX-03): the consumer NEVER throws to the caller. If the server is
// not yet serving (ECONNREFUSED) at start, if the dial itself cannot be built, or if
// the stream ends/errors later, it reconnects indefinitely with capped exponential
// backoff (floor on every successful 200). "Bounded" is the interval cap, not a
// give-up — it keeps trying for the life of the window.
//
// Cancellable (C3): a consumer is a disposable with stop(); it clears the reconnect
// timer, marks the consumer stopped, and aborts/destroys the in-flight request +
// socket so nothing leaks and `node --test` exits cleanly. A single-stop guard means
// no late callback fires after stop().

import * as http from 'node:http';

import type { Environment } from '../contracts/contracts';

// Backoff: start small, exponential, capped — reset to the floor on a 200.
const BACKOFF_FLOOR_MS = 500;
const BACKOFF_CAP_MS = 5000;

const OPEN_SESSION_PATH = '/local/sessions/events';

// One open-session frame, and the signal projected from it. This shape has no Pydantic
// model behind it and therefore no generated declaration: it is worker-internal and
// Go-only, and it is one of the exactly two shapes the extension declares by hand
// (slice 186's ruling; the other is lib/viewers.ts's `{pids}` report). It lives here
// because this module mints it — lib/plan.ts names it with a type-only import, which
// erases, so that module keeps its "imports nothing" property at runtime.
export interface OpenSessionSignal {
  name: string;
  cwd: string;
  windowId?: string;
  launchId?: string;
}

// The env-state frame: an `Environment` whose `issues` list has been checked to be
// present. `issues` is optional on the generated declaration because presence is read
// off the contract's required set, so this narrowing — derived from the declaration,
// never restating it — is what makes the unconditional issue-list reads downstream
// safe, with one check at the boundary instead of a cast at every use.
export type EnvironmentFrame = Environment & Required<Pick<Environment, 'issues'>>;

// A consumer is stopped, not disposed: it carries `stop()` alone, and the caller pushes
// a `{ dispose }` wrapper that calls it into context.subscriptions (C3).
export interface SseConsumer {
  stop(): void;
}

// Where to dial and how fast to retry. `openRequest` builds the ClientRequest for one
// connection; a caller that passes none gets the loopback dial below.
export interface SseDialOptions {
  host?: string;
  port?: number;
  path?: string;
  openRequest?: () => http.ClientRequest;
  backoffFloorMs?: number;
  backoffCapMs?: number;
}

interface SseConsumerOptions extends SseDialOptions {
  label: string;
  onFrame: (parsed: unknown) => void;
}

export interface OpenSessionConsumerOptions extends SseDialOptions {
  onSignal?: (signal: OpenSessionSignal) => void;
}

export interface EnvStateConsumerOptions extends SseDialOptions {
  openRequest: () => http.ClientRequest;
  onEnvironment?: (environment: EnvironmentFrame) => void;
}

// Dial the worker's localhost surface: plain http, no headers — the 127.0.0.1 bind is
// the security boundary and the surface carries NO bearer token by design (D071).
function loopbackOpener(options: SseDialOptions): () => http.ClientRequest {
  const host = options.host || '127.0.0.1';
  const port = options.port || 44556;
  return () => http.request({ host, port, path: options.path, method: 'GET' });
}

// startSseConsumer dials one channel and calls onFrame(parsed) with the decoded JSON
// of each `data:` frame, leaving what a frame MEANS to the caller. `label` names the
// channel in the dropped-frame warnings, so a garbled stream is diagnosable. It
// returns a disposable { stop } the caller pushes into context.subscriptions (C3).
// `openRequest` is called afresh on every reconnect.
function startSseConsumer(options: SseConsumerOptions): SseConsumer {
  const { label, onFrame } = options;
  const openRequest = options.openRequest || loopbackOpener(options);
  const floorMs =
    typeof options.backoffFloorMs === 'number' ? options.backoffFloorMs : BACKOFF_FLOOR_MS;
  const capMs = typeof options.backoffCapMs === 'number' ? options.backoffCapMs : BACKOFF_CAP_MS;

  let stopped = false;
  let backoffMs = floorMs;
  let timer: NodeJS.Timeout | null = null;
  let req: http.ClientRequest | null = null;

  // Schedule the next connect attempt after the current backoff, unless stopped.
  // Each reconnect doubles the backoff up to the cap; a successful 200 resets it
  // to the floor (in onResponse).
  function scheduleReconnect(): void {
    if (stopped) {
      return;
    }
    timer = setTimeout(connect, backoffMs);
    backoffMs = Math.min(backoffMs * 2, capMs);
  }

  function connect(): void {
    if (stopped) {
      return;
    }
    timer = null;

    // Per-connection SSE line buffer. A `data:` frame can split across TCP chunks,
    // so accumulate the remainder between chunks and only dispatch on a blank line.
    let buffer = '';
    // Accumulates the payload of `data:` lines for the current event until the
    // dispatching blank line. SSE allows multiple data lines per event; we join
    // them with newlines per the SSE spec, though the worker emits one per frame.
    let dataLines: string[] = [];
    // The response stream, captured in onResponse so teardown can detach its
    // data/end listeners. Its 'error' handler stays attached across the destroy,
    // exactly like the request's.
    let res: http.IncomingMessage | null = null;

    // Building the request is the one part of a connect that can fail synchronously:
    // Node parses the origin, checks the scheme against the module dialling it and
    // validates every header value, and throws on any of them. A pod that cannot be
    // dialled at all is retried like any other drop rather than thrown at the caller.
    try {
      req = openRequest();
    } catch (err) {
      console.warn(
        '[kubecoder-session-restore] ' + label + ' dial failed: ' +
          String(err instanceof Error && err.message ? err.message : err)
      );
      scheduleReconnect();
      return;
    }

    function dispatchEvent(): void {
      if (dataLines.length === 0) {
        return;
      }
      const payload = dataLines.join('\n');
      dataLines = [];
      let parsed: unknown;
      try {
        parsed = JSON.parse(payload);
      } catch {
        console.warn('[kubecoder-session-restore] ' + label + ' frame dropped: invalid JSON');
        return;
      }
      onFrame(parsed);
    }

    // Parse a single completed line (newline already stripped). Blank line ->
    // dispatch the accumulated event; `:`-comment line (keepalive) -> ignore; a
    // `data:` line -> accumulate its value (one optional leading space stripped).
    function handleLine(line: string): void {
      // Strip a trailing CR so CRLF-framed streams parse identically to LF.
      if (line.endsWith('\r')) {
        line = line.slice(0, -1);
      }
      if (line.length === 0) {
        dispatchEvent();
        return;
      }
      if (line.startsWith(':')) {
        // Comment line (e.g. `: keepalive`) — ignore, the stream is healthy.
        return;
      }
      if (line.startsWith('data:')) {
        let value = line.slice('data:'.length);
        if (value.startsWith(' ')) {
          value = value.slice(1);
        }
        dataLines.push(value);
      }
      // Any other field (id:, event:, retry:) is ignored — the worker emits only
      // bare `data:` frames and `:` comments.
    }

    // Response listeners are named (not inline arrows) so teardown can detach the
    // data/end pair by reference while leaving onStreamError attached.
    function onData(chunk: string): void {
      buffer += chunk;
      let index;
      while ((index = buffer.indexOf('\n')) !== -1) {
        const line = buffer.slice(0, index);
        buffer = buffer.slice(index + 1);
        handleLine(line);
      }
    }

    function onStreamEnd(): void {
      teardownAndReconnect();
    }

    function onStreamError(): void {
      teardownAndReconnect();
    }

    function onResponse(response: http.IncomingMessage): void {
      res = response;
      // Attach the response 'error' handler first, ahead of the non-200 return:
      // teardown destroys the socket under an in-flight response, and an
      // IncomingMessage with no 'error' listener throws that as an unhandled
      // exception. Like the request's, it stays attached through the destroy and
      // the torndown guard makes the late call a no-op.
      response.on('error', onStreamError);
      if (response.statusCode !== 200) {
        // Not a usable stream — drain and reconnect with backoff.
        response.resume();
        console.warn(
          '[kubecoder-session-restore] ' + label + ' stream non-200 status ' + response.statusCode
        );
        teardownAndReconnect();
        return;
      }
      // A 200 means connected (the worker flushed headers before any data) — reset
      // the backoff to the floor so the NEXT drop retries fast.
      backoffMs = floorMs;
      response.setEncoding('utf8');
      response.on('data', onData);
      response.on('end', onStreamEnd);
    }

    function onError(): void {
      // ECONNREFUSED (worker not yet serving) and mid-stream transport errors all
      // land here — reconnect with backoff, never throw.
      teardownAndReconnect();
    }

    // Tear down the current request + response and schedule a reconnect — the
    // torndown guard is what keeps that single-shot, and it carries real traffic:
    // destroying the request genuinely re-enters here via the surviving 'error'
    // listeners, and the early return is what stops a second scheduleReconnect().
    //
    // Detached here: the listeners that could keep feeding or resurrect this dead
    // connection — the response data/end pair, and the request 'response' handler
    // (a response arriving after the destroy must not restart the stream).
    // Left attached: BOTH 'error' handlers, so a destroy-time error is absorbed by
    // design rather than thrown as an unhandled exception (the lib/sessions.ts
    // cleanup pattern).
    let torndown = false;
    function teardownAndReconnect(): void {
      if (torndown) {
        return;
      }
      torndown = true;
      if (res) {
        res.removeListener('data', onData);
        res.removeListener('end', onStreamEnd);
        res = null;
      }
      if (req) {
        req.removeListener('response', onResponse);
        req.destroy();
        req = null;
      }
      scheduleReconnect();
    }

    req.on('response', onResponse);
    // The 'error' listener stays attached deliberately: destroying the request can
    // emit a late 'error', and an http.ClientRequest with no 'error' listener
    // throws it as an unhandled exception. The torndown guard makes it a no-op.
    req.on('error', onError);
    req.end();
  }

  // Kick off the first attempt immediately (no initial delay).
  connect();

  return {
    // stop() halts the reconnect loop and aborts the in-flight request + socket so
    // nothing leaks and no late callback fires after disposal (C3). Idempotent.
    stop(): void {
      if (stopped) {
        return;
      }
      stopped = true;
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      if (req) {
        req.destroy();
        req = null;
      }
    },
  };
}

function readField(parsed: unknown, field: string): unknown {
  return typeof parsed === 'object' && parsed !== null
    ? (parsed as Record<string, unknown>)[field]
    : undefined;
}

// startOpenSessionConsumer dials the open-session channel and calls
// onSignal({name,cwd}) for each well-formed frame.
export function startOpenSessionConsumer(options: OpenSessionConsumerOptions): SseConsumer {
  const { onSignal, ...dial } = options;
  return startSseConsumer({
    ...dial,
    path: dial.path || OPEN_SESSION_PATH,
    label: 'open-session',
    onFrame(parsed) {
      const name = readField(parsed, 'name');
      const cwd = readField(parsed, 'cwd');
      if (
        typeof name !== 'string' ||
        name.length === 0 ||
        typeof cwd !== 'string' ||
        cwd.length === 0
      ) {
        console.warn('[kubecoder-session-restore] open-session frame dropped: missing name or cwd');
        return;
      }
      if (onSignal) {
        // The projection is explicit, so a field the worker adds does NOT reach the
        // callback until it is named here. `windowId` is optional on the frame — the
        // worker omits it when the request had no originating window — so it is
        // carried only when it is a non-empty string. A frame without it therefore
        // projects byte-identically to the pre-R1 {name,cwd} shape, and a malformed
        // (non-string) one degrades to "no originating window", which every window
        // opens: the fail-open direction lib/plan.ts acceptsSignal documents.
        const signal: OpenSessionSignal = { name, cwd };
        const windowId = readField(parsed, 'windowId');
        if (typeof windowId === 'string' && windowId.length > 0) {
          signal.windowId = windowId;
        }
        // `launchId` is carried on exactly those terms (slice 131, R2): the worker
        // omits it unless the `kc` that emitted was an extension-launched panel's own
        // process, and a malformed one degrades to absent, which reads as "no panel of
        // mine" and leaves the frame to the ordinary open path.
        const launchId = readField(parsed, 'launchId');
        if (typeof launchId === 'string' && launchId.length > 0) {
          signal.launchId = launchId;
        }
        onSignal(signal);
      }
    },
  });
}

// The parse boundary for the pushed state. A declared type is not a check: the frame
// is whatever the socket delivered, and this is where an `Environment` is established
// — object, not an array, and carrying the `issues` list the contract always sends.
function isEnvironmentFrame(parsed: unknown): parsed is EnvironmentFrame {
  return (
    typeof parsed === 'object' &&
    parsed !== null &&
    !Array.isArray(parsed) &&
    Array.isArray((parsed as Record<string, unknown>).issues)
  );
}

// startEnvStateConsumer holds one connection to the controller's pushed environment
// state and calls onEnvironment(env) with the whole `Environment` each frame carries —
// the snapshot the stream opens with, and the state again on every change (slice 164).
// It is the window's ONLY state path: there is no read beside it and no schedule.
//
// The dial is the caller's, handed in as `openRequest` (lib/controller.ts builds it):
// this surface is authenticated and its origin comes from the pod's environment,
// neither of which belongs in an SSE reader.
//
// A frame is projected only when it carries the `issues` list the contract always
// sends; anything else is a garbled stream, dropped and logged. Nothing is delivered on
// a disconnect — a dropped stream is not an empty environment, so the caller keeps what
// it last knew while the reader reconnects.
export function startEnvStateConsumer(options: EnvStateConsumerOptions): SseConsumer {
  const { onEnvironment, ...dial } = options;
  return startSseConsumer({
    ...dial,
    label: 'env-state',
    onFrame(parsed) {
      if (!isEnvironmentFrame(parsed)) {
        console.warn('[kubecoder-session-restore] env-state frame dropped: not an environment');
        return;
      }
      if (onEnvironment) {
        onEnvironment(parsed);
      }
    },
  });
}

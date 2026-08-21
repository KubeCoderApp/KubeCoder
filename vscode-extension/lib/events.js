'use strict';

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
// built by lib/controller.js and handed in as `openRequest`.
//
// The subscribing window DECLARES its own id by dialling a path that carries
// `?windowId=<id>` (built by lib/window.js, slice 071 R1). Nothing here knows about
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

const http = require('node:http');

// Backoff: start small, exponential, capped — reset to the floor on a 200.
const BACKOFF_FLOOR_MS = 500;
const BACKOFF_CAP_MS = 5000;

// Dial the worker's localhost surface: plain http, no headers — the 127.0.0.1 bind is
// the security boundary and the surface carries NO bearer token by design (D071).
function loopbackOpener(options) {
  const host = options.host || '127.0.0.1';
  const port = options.port || 44556;
  return () => http.request({ host, port, path: options.path, method: 'GET' });
}

// startSseConsumer dials one channel and calls onFrame(parsed) with the decoded JSON
// of each `data:` frame, leaving what a frame MEANS to the caller. `label` names the
// channel in the dropped-frame warnings, so a garbled stream is diagnosable. It
// returns a disposable { stop } the caller pushes into context.subscriptions (C3).
// `openRequest` builds the ClientRequest for one connection and is called afresh on
// every reconnect; a caller that passes none gets the loopback dial above.
function startSseConsumer(options) {
  const { label, onFrame } = options;
  const openRequest = options.openRequest || loopbackOpener(options);
  const floorMs =
    typeof options.backoffFloorMs === 'number' ? options.backoffFloorMs : BACKOFF_FLOOR_MS;
  const capMs = typeof options.backoffCapMs === 'number' ? options.backoffCapMs : BACKOFF_CAP_MS;

  let stopped = false;
  let backoffMs = floorMs;
  let timer = null;
  let req = null;

  // Schedule the next connect attempt after the current backoff, unless stopped.
  // Each reconnect doubles the backoff up to the cap; a successful 200 resets it
  // to the floor (in onResponse).
  function scheduleReconnect() {
    if (stopped) {
      return;
    }
    timer = setTimeout(connect, backoffMs);
    backoffMs = Math.min(backoffMs * 2, capMs);
  }

  function connect() {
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
    let dataLines = [];
    // The response stream, captured in onResponse so teardown can detach its
    // data/end listeners. Its 'error' handler stays attached across the destroy,
    // exactly like the request's.
    let res = null;

    // Building the request is the one part of a connect that can fail synchronously:
    // Node parses the origin, checks the scheme against the module dialling it and
    // validates every header value, and throws on any of them. A pod that cannot be
    // dialled at all is retried like any other drop rather than thrown at the caller.
    try {
      req = openRequest();
    } catch (err) {
      console.warn(
        '[kubecoder-session-restore] ' + label + ' dial failed: ' +
          (err && err.message ? err.message : err)
      );
      scheduleReconnect();
      return;
    }

    function dispatchEvent() {
      if (dataLines.length === 0) {
        return;
      }
      const payload = dataLines.join('\n');
      dataLines = [];
      let parsed;
      try {
        parsed = JSON.parse(payload);
      } catch (err) {
        console.warn('[kubecoder-session-restore] ' + label + ' frame dropped: invalid JSON');
        return;
      }
      onFrame(parsed);
    }

    // Parse a single completed line (newline already stripped). Blank line ->
    // dispatch the accumulated event; `:`-comment line (keepalive) -> ignore; a
    // `data:` line -> accumulate its value (one optional leading space stripped).
    function handleLine(line) {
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
    function onData(chunk) {
      buffer += chunk;
      let index;
      while ((index = buffer.indexOf('\n')) !== -1) {
        const line = buffer.slice(0, index);
        buffer = buffer.slice(index + 1);
        handleLine(line);
      }
    }

    function onStreamEnd() {
      teardownAndReconnect();
    }

    function onStreamError() {
      teardownAndReconnect();
    }

    function onResponse(response) {
      res = response;
      // Attach the response 'error' handler first, ahead of the non-200 return:
      // teardown destroys the socket under an in-flight response, and an
      // IncomingMessage with no 'error' listener throws that as an unhandled
      // exception. Like the request's, it stays attached through the destroy and
      // the torndown guard makes the late call a no-op.
      res.on('error', onStreamError);
      if (res.statusCode !== 200) {
        // Not a usable stream — drain and reconnect with backoff.
        res.resume();
        console.warn(
          '[kubecoder-session-restore] ' + label + ' stream non-200 status ' + res.statusCode
        );
        teardownAndReconnect();
        return;
      }
      // A 200 means connected (the worker flushed headers before any data) — reset
      // the backoff to the floor so the NEXT drop retries fast.
      backoffMs = floorMs;
      res.setEncoding('utf8');
      res.on('data', onData);
      res.on('end', onStreamEnd);
    }

    function onError() {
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
    // design rather than thrown as an unhandled exception (the lib/sessions.js
    // cleanup pattern).
    let torndown = false;
    function teardownAndReconnect() {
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
    stop() {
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

// startOpenSessionConsumer dials the open-session channel and calls
// onSignal({name,cwd}) for each well-formed frame.
function startOpenSessionConsumer(options) {
  const onSignal = options && options.onSignal;
  return startSseConsumer({
    ...options,
    path: (options && options.path) || '/local/sessions/events',
    label: 'open-session',
    onFrame(parsed) {
      if (
        !parsed ||
        typeof parsed.name !== 'string' ||
        parsed.name.length === 0 ||
        typeof parsed.cwd !== 'string' ||
        parsed.cwd.length === 0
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
        // opens: the fail-open direction lib/plan.js acceptsSignal documents.
        const signal = { name: parsed.name, cwd: parsed.cwd };
        if (typeof parsed.windowId === 'string' && parsed.windowId.length > 0) {
          signal.windowId = parsed.windowId;
        }
        // `launchId` is carried on exactly those terms (slice 131, R2): the worker
        // omits it unless the `kc` that emitted was an extension-launched panel's own
        // process, and a malformed one degrades to absent, which reads as "no panel of
        // mine" and leaves the frame to the ordinary open path.
        if (typeof parsed.launchId === 'string' && parsed.launchId.length > 0) {
          signal.launchId = parsed.launchId;
        }
        onSignal(signal);
      }
    },
  });
}

// startEnvStateConsumer holds one connection to the controller's pushed environment
// state and calls onEnvironment(env) with the whole `Environment` each frame carries —
// the snapshot the stream opens with, and the state again on every change (slice 164).
// It is the window's ONLY state path: there is no read beside it and no schedule.
//
// The dial is the caller's, handed in as `openRequest` (lib/controller.js builds it):
// this surface is authenticated and its origin comes from the pod's environment,
// neither of which belongs in an SSE reader.
//
// A frame is projected only when it carries the `issues` list the contract always
// sends; anything else is a garbled stream, dropped and logged. Nothing is delivered on
// a disconnect — a dropped stream is not an empty environment, so the caller keeps what
// it last knew while the reader reconnects.
function startEnvStateConsumer(options) {
  const onEnvironment = options && options.onEnvironment;
  return startSseConsumer({
    ...options,
    label: 'env-state',
    onFrame(parsed) {
      if (
        !parsed ||
        typeof parsed !== 'object' ||
        Array.isArray(parsed) ||
        !Array.isArray(parsed.issues)
      ) {
        console.warn('[kubecoder-session-restore] env-state frame dropped: not an environment');
        return;
      }
      if (onEnvironment) {
        onEnvironment(parsed);
      }
    },
  });
}

module.exports = { startOpenSessionConsumer, startEnvStateConsumer };

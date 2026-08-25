import { test } from 'node:test';
import * as assert from 'node:assert';
import type {
  ClientRequest,
  IncomingMessage,
  OutgoingHttpHeaders,
  RequestListener,
  RequestOptions,
  ServerResponse,
} from 'node:http';
import type { AddressInfo, Socket } from 'node:net';
import type { EnvIssue, Environment } from '../contracts/contracts';
import type { EnvironmentFrame, OpenSessionSignal, SseConsumer } from '../lib/events';
import { startOpenSessionConsumer, startEnvStateConsumer } from '../lib/events';
import { declaredEventsPath } from '../lib/window';

// The transport is bound through `require` rather than `import * as`: the spy below
// REPLACES `request` for the length of a test, and TypeScript holds the members of an ES
// module namespace import read-only. It is the route test/controller.test.ts and
// test/support/harness.ts both take for the same reason.
const http: typeof import('node:http') = require('node:http');

// A server one test owns: the ephemeral port it bound, and the shutdown that lets the
// process exit. The two are separable — the late-binding server in TS-04-06 is handed
// back only its close.
interface ClosableServer {
  close(): Promise<void>;
}

interface StartedServer extends ClosableServer {
  port: number;
}

// Start an http server on an ephemeral port (listen(0)) with a per-test handler.
// Returns { port, close } — close() shuts the server down so the process exits
// cleanly. Mirrors test/sessions.test.ts's startServer.
function startServer(handler: RequestListener): Promise<StartedServer> {
  return new Promise<StartedServer>((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, '127.0.0.1', () => {
      // A listening TCP server's address() is an AddressInfo; the union in the platform
      // types is the Unix-socket half of the same call.
      const { port } = server.address() as AddressInfo;
      resolve({
        port,
        close: () =>
          new Promise<void>((res) => {
            server.close(() => res());
          }),
      });
    });
  });
}

// The request line as the server sees it. `IncomingMessage.url` is optional on the type
// because the interface is shared with the client half of an exchange; a request that
// reached a server handler always carries one.
function requestUrl(req: IncomingMessage): string {
  return req.url as string;
}

// The socket under a served response. `ServerResponse.socket` is `Socket | null` on the
// type because a response exists before it is bound to one and after the connection
// closes; a handler running inside the exchange is in neither window.
function servedSocket(res: ServerResponse): Socket {
  const socket = res.socket;
  assert.ok(socket, 'a served response is bound to its socket');
  return socket;
}

// The stream a handler opened, read back after the await that let the handler run. The
// assignment happens inside the handler, and a binding assigned in a callback is invisible
// to the compiler's flow analysis across the suspension — so the narrowing is stated as an
// assertion here, where what already proved the handler ran is the awaited event above it.
function openedStream(stream: ServerResponse | null): ServerResponse {
  assert.ok(stream, 'the server must have opened its stream');
  return stream;
}

// Write the SSE 200 + text/event-stream headers and flush (the worker flushes
// before any data on connect). Returns the live response so the handler can push
// frames or end it.
function openStream(res: ServerResponse): ServerResponse {
  res.writeHead(200, { 'content-type': 'text/event-stream' });
  // Force the headers out immediately, before any data.
  res.flushHeaders();
  return res;
}

// Wait until predicate() is true or the deadline elapses; poll on a short timer so
// the suite stays fast. Rejects on timeout so a missed event fails loudly.
function waitFor(predicate: () => boolean, timeoutMs?: number): Promise<void> {
  const deadline = Date.now() + (timeoutMs || 1000);
  return new Promise<void>((resolve, reject) => {
    const tick = () => {
      if (predicate()) {
        resolve();
      } else if (Date.now() > deadline) {
        reject(new Error('waitFor timed out'));
      } else {
        setTimeout(tick, 5);
      }
    };
    tick();
  });
}

// TS-04-01 — happy path: a single data frame yields one {name,cwd} callback.
test('delivers a {name,cwd} signal on a happy data frame', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    res.write('data: {"name":"claude","cwd":"/work/proj"}\n\n');
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 1);
    assert.deepStrictEqual(signals[0], { name: 'claude', cwd: '/work/proj' });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-02 — a `:` keepalive comment line is ignored (no callback) and the stream
// stays alive so a following data frame is still delivered.
test('ignores a : keepalive comment and keeps consuming', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    res.write(': keepalive\n\n');
    // Push a real frame shortly after the keepalive.
    setTimeout(() => {
      res.write('data: {"name":"after-keepalive","cwd":"/work/k"}\n\n');
    }, 20);
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 1);
    // Exactly one signal — the keepalive produced no callback.
    assert.strictEqual(signals.length, 1);
    assert.deepStrictEqual(signals[0], {
      name: 'after-keepalive',
      cwd: '/work/k',
    });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-03 — a frame split across two TCP chunks (mid-line) is reassembled.
test('reassembles a data frame split across two chunks', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    // Split mid-JSON so the parser must buffer across chunk boundaries.
    res.write('data: {"name":"split"');
    setTimeout(() => {
      res.write(',"cwd":"/work/split"}\n\n');
    }, 20);
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 1);
    assert.deepStrictEqual(signals[0], { name: 'split', cwd: '/work/split' });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// Let timers settle for ms milliseconds — used to prove a counter has STOPPED
// moving (no second reconnect, no reconnect after stop), which waitFor cannot do.
function settle(ms: number): Promise<void> {
  return new Promise<void>((res) => setTimeout(res, ms));
}

// TS-04-04 — a malformed / non-JSON data frame is dropped without throwing and the
// stream keeps working (a following well-formed frame is still delivered). Also
// covers a well-formed-JSON-but-missing-cwd frame being dropped.
test('drops malformed frames without throwing and keeps consuming', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    res.write('data: not json at all {\n\n');
    res.write('data: {"name":"only-name"}\n\n'); // missing cwd
    setTimeout(() => {
      res.write('data: {"name":"good","cwd":"/work/good"}\n\n');
    }, 20);
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 1);
    // The two bad frames produced no callback; only the good one did.
    assert.strictEqual(signals.length, 1);
    assert.deepStrictEqual(signals[0], { name: 'good', cwd: '/work/good' });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-05 — reconnect after the server drops the stream: a counter in the handler
// proves a second connection is made, and a frame on the second connection is
// delivered.
test('reconnects after the stream ends and delivers on the new connection', async () => {
  let connections = 0;
  const srv = await startServer((req, res) => {
    connections += 1;
    openStream(res);
    if (connections === 1) {
      // First connection: end the stream immediately to force a reconnect.
      res.end();
    } else {
      // Second connection: deliver a frame.
      res.write('data: {"name":"reconnected","cwd":"/work/rc"}\n\n');
    }
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    // Tiny backoff so the reconnect is fast and the suite stays quick.
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => connections >= 2 && signals.length >= 1, 2000);
    assert.ok(connections >= 2, 'expected a second connection');
    assert.deepStrictEqual(signals[0], { name: 'reconnected', cwd: '/work/rc' });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-06 — connection-refused at start does not throw, and a later successful
// connect still delivers. Start the consumer against a dead port, then bring a
// server up on that same port and assert a frame is delivered.
test('tolerates connection-refused at start and delivers once serving', async () => {
  // Obtain a free port by binding then closing (no listener -> refused).
  const probe = await startServer(() => {});
  const port = probe.port;
  await probe.close();

  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port,
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: (s) => signals.push(s),
  });

  // Bring a server up on the same port after the first (refused) attempt. The listen
  // callback RESOLVES the server rather than assigning it to an outer binding: an
  // assignment inside a callback is invisible to the compiler's flow analysis, so the
  // read after the await would have to be asserted back into existence.
  const srv = await new Promise<ClosableServer>((resolve) => {
    const server = http.createServer((req, res) => {
      openStream(res);
      res.write('data: {"name":"late","cwd":"/work/late"}\n\n');
    });
    server.listen(port, '127.0.0.1', () => {
      resolve({
        close: () =>
          new Promise<void>((res) => {
            server.close(() => res());
          }),
      });
    });
  });

  try {
    await waitFor(() => signals.length >= 1, 2000);
    assert.deepStrictEqual(signals[0], { name: 'late', cwd: '/work/late' });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-07 — stop() cleanly tears down so the test process exits: it halts the
// reconnect loop (no further connection attempts) and aborts the in-flight socket.
// We assert no new connection is made after stop() during the backoff window.
test('stop() halts reconnect and tears down cleanly', async () => {
  let connections = 0;
  const srv = await startServer((req, res) => {
    connections += 1;
    openStream(res);
    // End immediately so a still-running consumer would reconnect on the backoff.
    res.end();
  });
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    backoffFloorMs: 20,
    backoffCapMs: 40,
    onSignal: () => {},
  });
  try {
    // Let the first connection happen and the stream end.
    await waitFor(() => connections >= 1);
    const atStop = connections;
    consumer.stop();
    // stop() is idempotent — a second call is a harmless no-op.
    consumer.stop();
    // Wait well past the backoff; no further connection must be attempted.
    await new Promise<void>((res) => setTimeout(res, 80));
    assert.strictEqual(connections, atStop, 'no reconnect after stop()');
  } finally {
    await srv.close();
  }
});

// TS-04-08 — a single event split across two `data:` lines is accumulated and the
// values joined with `\n`, so the two lines form valid JSON that parses to one
// {name,cwd} signal (SSE multi-line data accumulation).
test('accumulates multiple data: lines for one event', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    // Two data lines whose joined payload is the valid JSON
    // {"name":"multi","cwd":"/work/multi"} (the join inserts the newline back in).
    res.write('data: {"name":"multi",\ndata: "cwd":"/work/multi"}\n\n');
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 1);
    assert.strictEqual(signals.length, 1);
    assert.deepStrictEqual(signals[0], { name: 'multi', cwd: '/work/multi' });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-09 — a non-200 status does not disable the consumer: the first connection
// replies 503 (no SSE), and the consumer reconnects and delivers a frame from the
// second connection.
test('reconnects after a non-200 status and delivers on the next connection', async () => {
  let connections = 0;
  const srv = await startServer((req, res) => {
    connections += 1;
    if (connections === 1) {
      // First connection: a non-200, no SSE stream.
      res.writeHead(503);
      res.end('unavailable');
    } else {
      // Second connection: a normal stream with a good frame.
      openStream(res);
      res.write('data: {"name":"after-503","cwd":"/work/ok"}\n\n');
    }
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => connections >= 2 && signals.length >= 1, 2000);
    assert.ok(connections >= 2, 'expected a second connection after the 503');
    assert.deepStrictEqual(signals[0], { name: 'after-503', cwd: '/work/ok' });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// The call the consumer dials, recovered from what the platform's wider signature
// admits. lib/events.ts builds ONE options object and passes no callback — the
// (url, options) form test/controller.test.ts narrows to is a different dial, and it
// fails by name here rather than being forwarded unchecked.
function dialledOptions(
  target: string | URL | RequestOptions,
  options?: RequestOptions | ((res: IncomingMessage) => void)
): RequestOptions {
  assert.ok(
    typeof target !== 'string' && !(target instanceof URL),
    'the consumer dials an options object'
  );
  assert.strictEqual(options, undefined, 'the consumer dials with no second argument');
  return target;
}

// A replacement for `http.request`. The platform declares it twice over —
// (origin-or-options, callback) and (url, options, callback) — so a replacement has to
// accept what either form passes; dialledOptions() narrows that back.
type RequestReplacement = (
  target: string | URL | RequestOptions,
  options?: RequestOptions | ((res: IncomingMessage) => void)
) => ClientRequest;

// What the spy below hands the test: the real requests the consumer opened, the
// responses they received, and the restore that puts the module back.
interface RequestSpy {
  requests: ClientRequest[];
  responses: IncomingMessage[];
  restore(): void;
}

// Spy on http.request so a test can reach the real ClientRequest/IncomingMessage
// the consumer created and inspect its listeners after teardown. lib/events.ts
// calls http.request at call time on the same module object this file requires,
// so patching the property is enough. restore() must run in a finally.
//
// A destroy-time late 'error' is real but not reliably reproducible from a server
// fixture (whether req.destroy() emits one depends on how far the response got),
// so these tests EMIT one on the captured object instead. That is the same event
// Node would deliver, and it is what makes the assertion deterministic: an
// EventEmitter with no 'error' listener THROWS on emit, so the detached-listener
// bug fails these tests rather than passing by luck.
function spyOnRequests(): RequestSpy {
  const requests: ClientRequest[] = [];
  const responses: IncomingMessage[] = [];
  const real = http.request;
  // The same transport, bound to the one form the consumer dials. `Function.call` on an
  // overloaded target resolves the LAST declaration — the (url, options) form lib/events.ts
  // never builds — so the form the forward takes is named here; `real` keeps the module's
  // own type for the restore.
  const realDial: (options: RequestOptions) => ClientRequest = real;
  const spyRequest: RequestReplacement = (target, options) => {
    const req = realDial.call(http, dialledOptions(target, options));
    requests.push(req);
    // Our own 'response' listener, separate from the consumer's — teardown removes
    // the consumer's by reference, so this one keeps capturing.
    req.on('response', (res) => responses.push(res));
    return req;
  };
  http.request = spyRequest;
  return {
    requests,
    responses,
    restore: () => {
      http.request = real;
    },
  };
}

// TS-04-10 — the crux of the teardown fix. R2: the request 'error' listener must
// stay attached THROUGH req.destroy(), neutralized by the torndown guard rather
// than by detachment. Asserts both halves: the listener is still there after the
// destroy, and firing a late error through it is absorbed (no unhandled throw, no
// second reconnect).
test('the request error listener survives destroy and the guard absorbs a late error', async () => {
  const spy = spyOnRequests();
  let connections = 0;
  const srv = await startServer((req, res) => {
    connections += 1;
    openStream(res);
    if (connections === 1) {
      // End the stream so the consumer tears down and destroys this request.
      res.end();
    } else {
      res.write('data: {"name":"after-teardown","cwd":"/work/t"}\n\n');
    }
  });
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: () => {},
  });
  try {
    await waitFor(() => connections >= 2, 2000);
    const first = spy.requests[0];
    assert.ok(first.destroyed, 'teardown must have destroyed the first request');
    assert.ok(
      first.listenerCount('error') >= 1,
      "the request 'error' listener must survive req.destroy()"
    );

    const before = connections;
    // The late destroy-time error. With the listener detached this line throws.
    first.emit('error', new Error('late ECONNRESET from destroy'));
    await settle(150);
    assert.strictEqual(
      connections,
      before,
      'the torndown guard must absorb the late error, not schedule a second reconnect'
    );
  } finally {
    spy.restore();
    consumer.stop();
    await srv.close();
  }
});

// TS-04-11 — the response half of R2: teardown detaches the response data/end
// listeners but leaves its 'error' handler attached, so a late error on the
// response stream is absorbed by the same guard instead of being swept off
// wholesale (the old removeAllListeners()).
test('the response error listener survives teardown and its late error is absorbed', async () => {
  const spy = spyOnRequests();
  let connections = 0;
  const srv = await startServer((req, res) => {
    connections += 1;
    openStream(res);
    if (connections === 1) {
      res.end();
    } else {
      res.write('data: {"name":"after-teardown","cwd":"/work/t"}\n\n');
    }
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: (s) => signals.push(s),
  });
  try {
    // Gate on the legitimate second-connection signal too, not just the
    // connection count: the server writes 'after-teardown' synchronously when
    // `connections` hits 2, but it still has to cross the loopback socket and
    // get parsed before onSignal fires. Snapshotting signalsBefore without
    // waiting for that arrival races it against the settle() below — under
    // adverse scheduling the legitimate signal lands during settle() and gets
    // misattributed to the synthetic zombie 'data' emit. Every sibling test
    // with this same first-dies/second-signals shape already gates on both
    // (e.g. TS-04-09, TS-04-12, TS-04-13).
    await waitFor(() => connections >= 2 && signals.length >= 1, 2000);
    const firstRes = spy.responses[0];
    assert.ok(
      firstRes.listenerCount('error') >= 1,
      "the response 'error' listener must survive teardown"
    );
    // ...while the parser feed IS detached, so a dead connection cannot keep
    // pushing frames. (The 'end' listener Node itself leaves attached here is its
    // internal responseOnEnd, not the consumer's.)
    assert.strictEqual(firstRes.listenerCount('data'), 0, "the response 'data' listener is detached");

    const before = connections;
    const signalsBefore = signals.length;
    firstRes.emit('data', 'data: {"name":"zombie","cwd":"/work/z"}\n\n');
    firstRes.emit('error', new Error('late response error'));
    await settle(150);
    assert.strictEqual(connections, before, 'the late response error must not reconnect again');
    assert.strictEqual(signals.length, signalsBefore, 'a dead response must not feed the parser');
  } finally {
    spy.restore();
    consumer.stop();
    await srv.close();
  }
});

// TS-04-12 — end-to-end against a real abrupt drop (transport-error entry point):
// the surviving 'error' listeners must not turn one drop into two reconnects.
test('an abrupt mid-stream drop reconnects exactly once', async () => {
  let connections = 0;
  const srv = await startServer((req, res) => {
    connections += 1;
    openStream(res);
    if (connections === 1) {
      // Deliver a frame, then kill the socket WITHOUT ending the response — the
      // client sees a transport error mid-stream, not a clean end.
      res.write('data: {"name":"before-drop","cwd":"/work/d"}\n\n');
      setTimeout(() => servedSocket(res).destroy(), 20);
    } else {
      // Hold the second connection open so any further reconnect would show up as
      // a third connection rather than being masked by another drop.
      res.write('data: {"name":"after-drop","cwd":"/work/d"}\n\n');
    }
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => connections >= 2 && signals.length >= 2, 2000);
    // Well past several backoff windows (floor 10ms, cap 20ms): the count must
    // have stopped at 2. A double-reconnect would land a third connection here.
    await settle(150);
    assert.strictEqual(connections, 2, 'the drop must schedule exactly one reconnect');
    assert.deepStrictEqual(signals, [
      { name: 'before-drop', cwd: '/work/d' },
      { name: 'after-drop', cwd: '/work/d' },
    ]);
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-13 — teardown from the clean stream-`end` entry point also schedules
// exactly one reconnect (the surviving 'error' listeners must not add a second).
test('a clean stream end reconnects exactly once', async () => {
  let connections = 0;
  const srv = await startServer((req, res) => {
    connections += 1;
    openStream(res);
    if (connections === 1) {
      res.end();
    } else {
      res.write('data: {"name":"after-end","cwd":"/work/e"}\n\n');
    }
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => connections >= 2 && signals.length >= 1, 2000);
    await settle(150);
    assert.strictEqual(connections, 2, 'the stream end must schedule exactly one reconnect');
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-14 — teardown from the non-200 entry point likewise reconnects exactly
// once. This path tears down with a response in flight and no data/end listeners
// attached, so it is the one that most needs the response 'error' handler to be
// attached ahead of the status check.
test('a non-200 status reconnects exactly once', async () => {
  let connections = 0;
  const srv = await startServer((req, res) => {
    connections += 1;
    if (connections === 1) {
      res.writeHead(503);
      res.end('unavailable');
    } else {
      openStream(res);
      res.write('data: {"name":"after-non200","cwd":"/work/n"}\n\n');
    }
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => connections >= 2 && signals.length >= 1, 2000);
    await settle(150);
    assert.strictEqual(connections, 2, 'the non-200 must schedule exactly one reconnect');
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-15 — stop() racing a teardown-in-flight leaves nothing behind: stop() is
// called from the signal callback while the server is already tearing the socket
// down, so the destroy-time error lands after stop(). No reconnect, no late
// callback, and the process still exits cleanly (no dangling handle).
test('stop() during a teardown-in-flight leaves no reconnect or late callback', async () => {
  let connections = 0;
  const srv = await startServer((req, res) => {
    connections += 1;
    openStream(res);
    res.write('data: {"name":"pre-stop","cwd":"/work/s"}\n\n');
    // Kill the socket just after the frame, so the transport error is in flight
    // around the moment stop() runs.
    setTimeout(() => servedSocket(res).destroy(), 10);
  });
  const signals: OpenSessionSignal[] = [];
  // The consumer disposes itself from its own callback, so the binding is read inside
  // the object it is initialised from. An annotated const is what carries that: the
  // callback runs long after the assignment, and nothing can null it in between.
  const consumer: SseConsumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: (s) => {
      signals.push(s);
      // Dispose while the drop is on its way.
      consumer.stop();
    },
  });
  try {
    await waitFor(() => signals.length >= 1, 2000);
    await settle(150);
    assert.strictEqual(connections, 1, 'no reconnect after stop()');
    assert.strictEqual(signals.length, 1, 'no late callback after stop()');
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// Window-id routing (slice 071, R1). Two halves live here: the frame's optional
// windowId must survive the consumer's explicit two-field projection, and the
// window's own declaration must ride the subscribe URL on every connect.

// TS-04-16 — a frame carrying windowId delivers it to the callback. The projection
// in dispatchEvent is explicit, so this is the line that would silently drop the
// field and leave every window opening everything.
test('carries a frame windowId through to the callback', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    res.write('data: {"name":"routed","cwd":"/work/r","windowId":"win-a"}\n\n');
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 1);
    assert.deepStrictEqual(signals[0], {
      name: 'routed',
      cwd: '/work/r',
      windowId: 'win-a',
    });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-17 — a frame WITHOUT windowId still yields a well-formed signal and is not
// rejected. The worker omits the field entirely when there is no originating
// window, so this is the bot / plain pod-shell path: the projected object must be
// byte-identical to the pre-R1 shape, with no windowId key at all.
test('a frame without windowId yields the unchanged {name,cwd} signal', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    res.write('data: {"name":"no-window","cwd":"/work/n"}\n\n');
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 1);
    assert.deepStrictEqual(signals[0], { name: 'no-window', cwd: '/work/n' });
    assert.strictEqual('windowId' in signals[0], false);
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-18 — a malformed (non-string / empty) windowId does not crash the consumer
// and is NOT coerced onto the signal. Not coercing is what stops it wrongly
// matching another window: a stringified 42 would be accepted by a window that
// happened to mint "42". It degrades to absent, which every window opens.
test('a malformed windowId is dropped rather than coerced', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    res.write('data: {"name":"numeric","cwd":"/work/x","windowId":42}\n\n');
    res.write('data: {"name":"nulled","cwd":"/work/x","windowId":null}\n\n');
    res.write('data: {"name":"objected","cwd":"/work/x","windowId":{"a":1}}\n\n');
    res.write('data: {"name":"blank","cwd":"/work/x","windowId":""}\n\n');
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 4);
    // All four delivered (no throw, no spurious rejection) and none carries a
    // windowId key — so none can compare equal to any window's minted id.
    assert.deepStrictEqual(
      signals.map((s) => s.name),
      ['numeric', 'nulled', 'objected', 'blank']
    );
    for (const s of signals) {
      assert.strictEqual('windowId' in s, false, s.name + ' must carry no windowId');
    }
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// The launch-id channel (slice 131, R2). Same explicit projection, same terms as
// windowId: carried only when the worker sent a non-empty string one.

test('carries a frame launchId through to the callback', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    res.write(
      'data: {"name":"picked","cwd":"/work/r","windowId":"win-a","launchId":"launch-1"}\n\n'
    );
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 1);
    assert.deepStrictEqual(signals[0], {
      name: 'picked',
      cwd: '/work/r',
      windowId: 'win-a',
      launchId: 'launch-1',
    });
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// A frame with no launchId is every frame the worker emitted before this channel
// existed — an absent key, never an empty string, so nothing can match a window's
// minted id by comparing '' to ''. Malformed values degrade to the same absence.
test('an absent or malformed launchId is dropped rather than coerced', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    res.write('data: {"name":"plain","cwd":"/work/x"}\n\n');
    res.write('data: {"name":"numeric","cwd":"/work/x","launchId":42}\n\n');
    res.write('data: {"name":"nulled","cwd":"/work/x","launchId":null}\n\n');
    res.write('data: {"name":"blank","cwd":"/work/x","launchId":""}\n\n');
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 4);
    assert.deepStrictEqual(
      signals.map((s) => s.name),
      ['plain', 'numeric', 'nulled', 'blank']
    );
    for (const s of signals) {
      assert.strictEqual('launchId' in s, false, s.name + ' must carry no launchId');
    }
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-19 — the declaration reaches the worker on the request URL, and a forced
// reconnect re-sends it. The declaration rides the `path` option, which connect()
// rebuilds every attempt, so an indefinitely reconnecting window keeps declaring
// (CT-28). Asserting the SECOND url is the point: a declaration computed once
// outside the connect loop would pass the first assertion and fail this one.
test('declares the window id on the subscribe URL, on every connect', async () => {
  const urls: string[] = [];
  let connections = 0;
  const srv = await startServer((req, res) => {
    urls.push(requestUrl(req));
    connections += 1;
    openStream(res);
    if (connections === 1) {
      // Drop the stream so the consumer reconnects and re-declares.
      res.end();
    } else {
      res.write('data: {"name":"declared","cwd":"/work/d"}\n\n');
    }
  });
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    path: declaredEventsPath('/local/sessions/events', 'win-a'),
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: () => {},
  });
  try {
    await waitFor(() => urls.length >= 2, 2000);
    assert.strictEqual(urls[0], '/local/sessions/events?windowId=win-a');
    assert.strictEqual(
      urls[1],
      '/local/sessions/events?windowId=win-a',
      'the reconnect must re-send the declaration'
    );
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// TS-04-20 — a window with no minted id declares NOTHING: the base path, with no
// windowId parameter for the worker to read. Worker-side that is "declared none",
// which accepts every signal — the fail-open half that must match this window's own
// open-everything filter.
test('declares nothing when the window has no minted id', async () => {
  const urls: string[] = [];
  const srv = await startServer((req, res) => {
    urls.push(requestUrl(req));
    openStream(res);
    res.write('data: {"name":"undeclared","cwd":"/work/u"}\n\n');
  });
  const signals: OpenSessionSignal[] = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port: srv.port,
    path: declaredEventsPath('/local/sessions/events', ''),
    onSignal: (s) => signals.push(s),
  });
  try {
    await waitFor(() => signals.length >= 1);
    assert.strictEqual(urls[0], '/local/sessions/events');
    assert.strictEqual(urls[0].includes('windowId'), false);
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// ---------------------------------------------------------------------------
// The controller's pushed environment state (slice 164)
// ---------------------------------------------------------------------------

// The dial is the caller's, so these build it the way lib/controller.ts does — an
// authenticated GET on an origin from the pod's environment. Everything below asserts
// that the reader treats it exactly like the loopback channel once it is open.
function envStateOpener(
  port: number,
  seen?: string[],
  headers?: OutgoingHttpHeaders
): () => ClientRequest {
  return () => {
    const req = http.request({
      host: '127.0.0.1',
      port,
      path: '/environments/env-a1b2c3/state',
      method: 'GET',
      headers: headers || { accept: 'text/event-stream', authorization: 'Bearer token-abc' },
    });
    if (seen) {
      seen.push(req.path);
    }
    return req;
  };
}

// An environment as the controller pushes it: camelCase, `issues` always present. Only
// a slice of the twenty fields — the reader hands the frame on verbatim, so what it does
// not read is carried through untouched. The slice is projected off the generated
// declaration, so a contract rename breaks the compile rather than the fixture.
type EnvironmentBody = Pick<Environment, 'envId' | 'name' | 'status' | 'mode' | 'setupRunning'> &
  Required<Pick<Environment, 'issues'>>;

function environmentFrame(issues: EnvIssue[], extra?: Partial<Environment>): string {
  const body: EnvironmentBody = {
    envId: 'env-a1b2c3',
    name: 'Test Repo',
    status: 'running',
    mode: 'normal',
    setupRunning: false,
    issues,
  };
  return JSON.stringify({ ...body, ...extra });
}

// The snapshot the stream opens with IS the window's state: a window that attaches long
// after an entry landed on the list learns it on connect, with no read of its own.
test('delivers the whole environment the stream opens with', async () => {
  const srv = await startServer((req, res) => {
    openStream(res);
    res.write('data: ' + environmentFrame([{ severity: 'warning', title: 'setup failed' }]) + '\n\n');
  });
  const pushed: EnvironmentFrame[] = [];
  const consumer = startEnvStateConsumer({
    openRequest: envStateOpener(srv.port),
    onEnvironment: (env) => {
      pushed.push(env);
    },
  });
  try {
    await waitFor(() => pushed.length === 1);
    assert.strictEqual(pushed[0].envId, 'env-a1b2c3');
    assert.strictEqual(pushed[0].mode, 'normal');
    assert.deepStrictEqual(pushed[0].issues, [{ severity: 'warning', title: 'setup failed' }]);
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// The change arm: every later frame carries the whole state again, so the caller never
// merges and never asks for the rest.
test('delivers every later frame whole, in order', async () => {
  let stream: ServerResponse | null = null;
  const srv = await startServer((req, res) => {
    stream = openStream(res);
    res.write('data: ' + environmentFrame([]) + '\n\n');
  });
  const pushed: EnvironmentFrame[] = [];
  const consumer = startEnvStateConsumer({
    openRequest: envStateOpener(srv.port),
    onEnvironment: (env) => {
      pushed.push(env);
    },
  });
  try {
    await waitFor(() => pushed.length === 1);
    // The handler assigned it while the await was suspended, which the compiler's flow
    // analysis cannot see; the delivered frame above is what proves it ran.
    const open = openedStream(stream);
    open.write('data: ' + environmentFrame([{ severity: 'error', title: 'pod failed' }]) + '\n\n');
    open.write(': keepalive\n\n');
    open.write('data: ' + environmentFrame([], { statusReason: 'one service is missing' }) + '\n\n');
    await waitFor(() => pushed.length === 3);
    assert.deepStrictEqual(pushed.map((env) => env.issues.length), [0, 1, 0]);
    assert.strictEqual(pushed[2].statusReason, 'one service is missing');
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// The one field the projection insists on is the one the contract always sends: a frame
// without it is a garbled stream, not an environment with nothing to report — a caller
// that presented it would read the absence as "no issues".
test('drops a frame that is not an environment and keeps consuming', async () => {
  let stream: ServerResponse | null = null;
  const srv = await startServer((req, res) => {
    stream = openStream(res);
  });
  const pushed: EnvironmentFrame[] = [];
  const consumer = startEnvStateConsumer({
    openRequest: envStateOpener(srv.port),
    onEnvironment: (env) => {
      pushed.push(env);
    },
  });
  try {
    await waitFor(() => stream !== null);
    const open = openedStream(stream);
    open.write('data: {"envId":"env-a1b2c3","status":"running"}\n\n');
    open.write('data: []\n\n');
    open.write('data: null\n\n');
    open.write('data: "running"\n\n');
    open.write('data: ' + environmentFrame([]) + '\n\n');
    await waitFor(() => pushed.length === 1);
    await settle(50);
    assert.strictEqual(pushed.length, 1, 'only the environment frame was delivered');
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// A dropped stream delivers NOTHING: the window keeps what it last knew and the reader
// re-dials, which is what makes the snapshot on connect the whole recovery path.
test('a dropped stream delivers nothing and re-dials for a fresh snapshot', async () => {
  const dials: string[] = [];
  let stream: ServerResponse | null = null;
  const srv = await startServer((req, res) => {
    dials.push(requestUrl(req));
    stream = openStream(res);
    res.write('data: ' + environmentFrame(dials.length === 1 ? [] : [{ severity: 'error', title: 'pod failed' }]) + '\n\n');
  });
  const pushed: EnvironmentFrame[] = [];
  const consumer = startEnvStateConsumer({
    openRequest: envStateOpener(srv.port),
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onEnvironment: (env) => {
      pushed.push(env);
    },
  });
  try {
    await waitFor(() => pushed.length === 1);
    openedStream(stream).end();
    await waitFor(() => pushed.length === 2);
    assert.strictEqual(dials.length, 2);
    assert.deepStrictEqual(pushed[1].issues, [{ severity: 'error', title: 'pod failed' }]);
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// A dial that cannot be BUILT is a broken pod, not a request failure — the reader
// absorbs the throw, names it and keeps trying, because giving up would leave the
// window with no state path at all.
test('a throwing opener is absorbed, named and retried', async () => {
  const realWarn = console.warn;
  const warnings: string[] = [];
  console.warn = (message: unknown): void => {
    warnings.push(String(message));
  };
  let attempts = 0;
  const consumer = startEnvStateConsumer({
    backoffFloorMs: 10,
    backoffCapMs: 20,
    openRequest: () => {
      attempts += 1;
      throw new Error('Invalid URL');
    },
    onEnvironment: () => {},
  });
  try {
    await waitFor(() => attempts >= 2);
    assert.ok(
      warnings.some((line) => line.includes('env-state dial failed: Invalid URL')),
      warnings.join(' | ')
    );
  } finally {
    consumer.stop();
    console.warn = realWarn;
  }
});

// What the env-state server records off each connect. The two headers are optional
// because their ABSENCE is what a reader that rebuilt the request would produce, and
// these are the assertions that would catch it.
interface SeenConnect {
  url: string;
  authorization?: string;
  accept?: string;
}

// The request the opener built is used verbatim, headers included: the reader adds
// nothing and rewrites nothing, which is what keeps the bearer out of it.
test('dials with the request the opener built, on every connect', async () => {
  const seen: SeenConnect[] = [];
  const srv = await startServer((req, res) => {
    seen.push({ url: requestUrl(req), authorization: req.headers.authorization, accept: req.headers.accept });
    openStream(res);
    res.write('data: ' + environmentFrame([]) + '\n\n');
    res.end();
  });
  const pushed: EnvironmentFrame[] = [];
  const consumer = startEnvStateConsumer({
    openRequest: envStateOpener(srv.port),
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onEnvironment: (env) => {
      pushed.push(env);
    },
  });
  try {
    await waitFor(() => seen.length >= 2);
    for (const request of seen) {
      assert.strictEqual(request.url, '/environments/env-a1b2c3/state');
      assert.strictEqual(request.authorization, 'Bearer token-abc');
      assert.strictEqual(request.accept, 'text/event-stream');
    }
  } finally {
    consumer.stop();
    await srv.close();
  }
});

// A stopped consumer delivers nothing late (C3), the property every disposable here has.
test('a stopped env-state consumer never delivers', async () => {
  let stream: ServerResponse | null = null;
  const srv = await startServer((req, res) => {
    stream = openStream(res);
  });
  const pushed: EnvironmentFrame[] = [];
  const consumer = startEnvStateConsumer({
    openRequest: envStateOpener(srv.port),
    onEnvironment: (env) => {
      pushed.push(env);
    },
  });
  try {
    await waitFor(() => stream !== null);
    consumer.stop();
    openedStream(stream).write('data: ' + environmentFrame([]) + '\n\n');
    await settle(80);
    assert.strictEqual(pushed.length, 0);
  } finally {
    await srv.close();
  }
});

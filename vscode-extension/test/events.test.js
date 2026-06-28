'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const { startOpenSessionConsumer } = require('../lib/events');

// Start an http server on an ephemeral port (listen(0)) with a per-test handler.
// Returns { port, close } — close() shuts the server down so the process exits
// cleanly. Mirrors test/sessions.test.js's startServer.
function startServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        port,
        close: () =>
          new Promise((res) => {
            server.close(() => res());
          }),
      });
    });
  });
}

// Write the SSE 200 + text/event-stream headers and flush (the worker flushes
// before any data on connect). Returns the live response so the handler can push
// frames or end it.
function openStream(res) {
  res.writeHead(200, { 'content-type': 'text/event-stream' });
  // Force the headers out immediately, before any data.
  res.flushHeaders();
  return res;
}

// Wait until predicate() is true or the deadline elapses; poll on a short timer so
// the suite stays fast. Rejects on timeout so a missed event fails loudly.
function waitFor(predicate, timeoutMs) {
  const deadline = Date.now() + (timeoutMs || 1000);
  return new Promise((resolve, reject) => {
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
  const signals = [];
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
  const signals = [];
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
  const signals = [];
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
  const signals = [];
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
  const signals = [];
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

  const signals = [];
  const consumer = startOpenSessionConsumer({
    host: '127.0.0.1',
    port,
    backoffFloorMs: 10,
    backoffCapMs: 20,
    onSignal: (s) => signals.push(s),
  });

  // Bring a server up on the same port after the first (refused) attempt.
  let srv = null;
  await new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      openStream(res);
      res.write('data: {"name":"late","cwd":"/work/late"}\n\n');
    });
    server.listen(port, '127.0.0.1', () => {
      srv = {
        close: () =>
          new Promise((res) => {
            server.close(() => res());
          }),
      };
      resolve();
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
    await new Promise((res) => setTimeout(res, 80));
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
  const signals = [];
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
  const signals = [];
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

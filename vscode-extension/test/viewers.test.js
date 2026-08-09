'use strict';

// Unit coverage over lib/viewers.js (slice 108): the viewer-presence reporter's payload,
// its heartbeat, its disposal, and every failure path it has to survive. Real localhost
// servers on ephemeral ports, the fixture pattern the rest of the suite uses.

const { test } = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const { startViewerReporter, viewerPids, DEFAULT_INTERVAL_MS } = require('../lib/viewers');

// Start an http server on an ephemeral port (listen(0)) with a per-test handler. Mirrors
// test/sessions.test.js's startServer.
function startServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        port,
        close: () =>
          new Promise((res) => {
            server.closeAllConnections();
            server.close(() => res());
          }),
      });
    });
  });
}

// A server that records every viewer report and answers the worker's 204.
function startViewerServer(reports, requests) {
  return startServer((req, res) => {
    let raw = '';
    req.setEncoding('utf8');
    req.on('data', (chunk) => {
      raw += chunk;
    });
    req.on('end', () => {
      requests.push({ method: req.method, url: req.url, headers: req.headers });
      reports.push(JSON.parse(raw));
      res.writeHead(204);
      res.end();
    });
  });
}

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

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// Capture console.warn so a deliberate failure path does not pollute the test output, and
// so the "did it name the cause" half of quiet-failure logging is assertable.
function captureWarn() {
  const lines = [];
  const original = console.warn;
  console.warn = (line) => lines.push(String(line));
  return {
    lines,
    restore() {
      console.warn = original;
    },
  };
}

// The payload is the pid set, and only what can be a pid.
test('viewerPids drops everything that is not a pid, and duplicates', () => {
  assert.deepStrictEqual(
    viewerPids([4102, undefined, 4102, null, 0, -3, '4104', 7.5, NaN, 4103]),
    [4102, 4103]
  );
  // No panels open is a legitimate report, not a reason to send nothing.
  assert.deepStrictEqual(viewerPids([]), []);
  assert.deepStrictEqual(viewerPids(undefined), []);
});

// The shipped heartbeat is the ruled one.
test('the default heartbeat is 5s — six reports inside the worker grace window', () => {
  assert.strictEqual(DEFAULT_INTERVAL_MS, 5000);
});

// The wire shape: POST {"pids":[…]} and no credential.
test('posts the collected pids as {pids:[…]} carrying no bearer token', async () => {
  const reports = [];
  const requests = [];
  const srv = await startViewerServer(reports, requests);
  const reporter = startViewerReporter({
    host: '127.0.0.1',
    port: srv.port,
    path: '/local/viewers',
    intervalMs: 60000,
    collect: () => Promise.resolve([4102, 4103]),
  });
  try {
    await waitFor(() => reports.length >= 1);
    assert.deepStrictEqual(reports[0], { pids: [4102, 4103] });
    assert.strictEqual(requests[0].method, 'POST');
    assert.strictEqual(requests[0].url, '/local/viewers');
    assert.strictEqual(requests[0].headers['content-type'], 'application/json');
    // The localhost surface is token-free by design — the bind is the boundary (D071).
    assert.strictEqual(requests[0].headers.authorization, undefined);
  } finally {
    reporter.stop();
    await srv.close();
  }
});

// A window with no panels open still reports; an empty snapshot claims
// nothing rather than saying nothing.
test('reports an empty pid set when the window has no panels open', async () => {
  const reports = [];
  const srv = await startViewerServer(reports, []);
  const reporter = startViewerReporter({
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => Promise.resolve([]),
  });
  try {
    await waitFor(() => reports.length >= 1);
    assert.deepStrictEqual(reports[0], { pids: [] });
  } finally {
    reporter.stop();
    await srv.close();
  }
});

// The heartbeat: reports keep coming, and each one re-reads the panel set.
test('the heartbeat re-collects and re-posts on every tick', async () => {
  const reports = [];
  const srv = await startViewerServer(reports, []);
  const sets = [[4102], [4102, 4103], [4103]];
  let call = 0;
  const reporter = startViewerReporter({
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 20,
    collect: () => Promise.resolve(sets[Math.min(call++, sets.length - 1)]),
  });
  try {
    await waitFor(() => reports.length >= 3);
    assert.deepStrictEqual(reports.slice(0, 3), [
      { pids: [4102] },
      { pids: [4102, 4103] },
      { pids: [4103] },
    ]);
  } finally {
    reporter.stop();
    await srv.close();
  }
});

// report() is the open/close path: it posts now, without waiting a tick.
test('report() posts immediately, off the heartbeat', async () => {
  const reports = [];
  const srv = await startViewerServer(reports, []);
  let pids = [4102];
  const reporter = startViewerReporter({
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => Promise.resolve(pids),
  });
  try {
    await waitFor(() => reports.length >= 1);
    pids = [4102, 4109];
    await reporter.report();
    assert.deepStrictEqual(reports[1], { pids: [4102, 4109] });
  } finally {
    reporter.stop();
    await srv.close();
  }
});

// stop() ends the heartbeat and every later report, and is idempotent. The
// silence after it is the signal the worker reaps on, so a reporter that only looked
// stopped would keep a dead window's clients claimed.
test('stop() halts the heartbeat and makes a later report a no-op', async () => {
  const reports = [];
  const srv = await startViewerServer(reports, []);
  const reporter = startViewerReporter({
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 20,
    collect: () => Promise.resolve([4102]),
  });
  try {
    await waitFor(() => reports.length >= 2);
    reporter.stop();
    reporter.stop();
    const atStop = reports.length;
    await reporter.report();
    await sleep(80);
    assert.strictEqual(reports.length, atStop);
  } finally {
    await srv.close();
  }
});

// The worker is not serving yet (or is an older build with no such route):
// the cause is named once and the heartbeat carries on.
test('a refused connection names its cause and does not stop the heartbeat', async () => {
  // Bind then close to obtain a port that is now free, so the connect is refused.
  const dead = await startServer(() => {});
  const deadPort = dead.port;
  await dead.close();

  const warn = captureWarn();
  const reporter = startViewerReporter({
    host: '127.0.0.1',
    port: deadPort,
    intervalMs: 20,
    collect: () => Promise.resolve([4102]),
  });
  try {
    await waitFor(() => warn.lines.length >= 2);
    assert.match(warn.lines[0], /viewer report failed: request error: /);
  } finally {
    reporter.stop();
    warn.restore();
  }
});

// A worker that answers something other than 204.
test('a non-204 answer names the status', async () => {
  const srv = await startServer((req, res) => {
    req.resume();
    res.writeHead(404);
    res.end();
  });
  const warn = captureWarn();
  const reporter = startViewerReporter({
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 60000,
    collect: () => Promise.resolve([4102]),
  });
  try {
    await waitFor(() => warn.lines.length >= 1);
    assert.match(warn.lines[0], /viewer report failed: non-204 status 404/);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// A worker that never answers: the request is bounded and torn down, so a
// stalled surface cannot leave a socket behind for the next heartbeat to pile onto.
test('a stalled worker times out and names the timeout', async () => {
  const srv = await startServer((req) => {
    req.resume();
  });
  const warn = captureWarn();
  const reporter = startViewerReporter({
    host: '127.0.0.1',
    port: srv.port,
    timeoutMs: 30,
    intervalMs: 60000,
    collect: () => Promise.resolve([4102]),
  });
  try {
    await waitFor(() => warn.lines.length >= 1);
    assert.match(warn.lines[0], /viewer report failed: timeout after 30ms/);
    // A late event from the timeout-driven destroy must not log a second cause.
    await sleep(50);
    assert.strictEqual(warn.lines.length, 1);
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

// The pid read is the caller's, over a host API: a failure there is named and
// posts nothing, and the next tick tries again.
test('a failing pid read posts nothing, names the cause and survives', async () => {
  const reports = [];
  const srv = await startViewerServer(reports, []);
  const warn = captureWarn();
  let fail = true;
  const reporter = startViewerReporter({
    host: '127.0.0.1',
    port: srv.port,
    intervalMs: 20,
    collect: () => (fail ? Promise.reject(new Error('host went away')) : Promise.resolve([4102])),
  });
  try {
    await waitFor(() => warn.lines.length >= 1);
    assert.match(warn.lines[0], /viewer report failed: panel read failed: host went away/);
    assert.deepStrictEqual(reports, []);
    fail = false;
    await waitFor(() => reports.length >= 1);
    assert.deepStrictEqual(reports[0], { pids: [4102] });
  } finally {
    reporter.stop();
    warn.restore();
    await srv.close();
  }
});

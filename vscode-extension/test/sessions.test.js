'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const { fetchSessions } = require('../lib/sessions');

// Start an http server on an ephemeral port (listen(0)) with a per-test handler.
// Returns { port, close } — close() shuts the server down so the process exits
// cleanly.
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

// TS-02-01 — happy path: 200 with a sessions array is returned unchanged.
test('returns the parsed sessions array on a 200 happy path', async () => {
  const sessions = [
    { name: 'claude', state: 'running', cwd: '/work/proj' },
    { name: 'claude-2', state: 'stopped', cwd: '/work/other' },
  ];
  const srv = await startServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ sessions }));
  });
  try {
    const result = await fetchSessions({ host: '127.0.0.1', port: srv.port });
    assert.deepStrictEqual(result, sessions);
  } finally {
    await srv.close();
  }
});

// TS-02-02 — 200 with an empty sessions array.
test('returns an empty array for { sessions: [] }', async () => {
  const srv = await startServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ sessions: [] }));
  });
  try {
    const result = await fetchSessions({ host: '127.0.0.1', port: srv.port });
    assert.deepStrictEqual(result, []);
  } finally {
    await srv.close();
  }
});

// TS-02-03 — non-200 status.
test('returns [] on a non-200 status, no throw', async () => {
  const srv = await startServer((req, res) => {
    res.writeHead(500);
    res.end('boom');
  });
  try {
    const result = await fetchSessions({ host: '127.0.0.1', port: srv.port });
    assert.deepStrictEqual(result, []);
  } finally {
    await srv.close();
  }
});

// TS-02-04 — invalid / malformed JSON body.
test('returns [] on a non-JSON body, no throw', async () => {
  const srv = await startServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end('not json at all {');
  });
  try {
    const result = await fetchSessions({ host: '127.0.0.1', port: srv.port });
    assert.deepStrictEqual(result, []);
  } finally {
    await srv.close();
  }
});

// TS-02-05 — valid JSON but missing/non-array sessions.
test('returns [] when sessions is missing or not an array', async () => {
  const missing = await startServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ other: true }));
  });
  try {
    const result = await fetchSessions({ host: '127.0.0.1', port: missing.port });
    assert.deepStrictEqual(result, []);
  } finally {
    await missing.close();
  }

  const notArray = await startServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ sessions: 'nope' }));
  });
  try {
    const result = await fetchSessions({ host: '127.0.0.1', port: notArray.port });
    assert.deepStrictEqual(result, []);
  } finally {
    await notArray.close();
  }
});

// TS-02-06 — connection refused (no listener).
test('returns [] when the connection is refused, no throw', async () => {
  // Bind then immediately close to obtain a port that is now free, so the
  // connect is refused deterministically.
  const srv = await startServer(() => {});
  const deadPort = srv.port;
  await srv.close();

  const result = await fetchSessions({ host: '127.0.0.1', port: deadPort });
  assert.deepStrictEqual(result, []);
});

// TS-02-07 — timeout (slow handler) -> [] before the handler responds; the
// pending socket is destroyed and listeners cleared so the process exits cleanly,
// and the single-settle guard makes the timeout-driven destroy's late 'error' a
// no-op (resolves exactly once).
test('returns [] on timeout and resolves exactly once, no throw', async () => {
  let resolveCount = 0;
  let timer = null;
  const srv = await startServer((req, res) => {
    // Hold the response open well past the client timeout.
    timer = setTimeout(() => {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ sessions: [] }));
    }, 1000);
  });
  try {
    const promise = fetchSessions({
      host: '127.0.0.1',
      port: srv.port,
      timeoutMs: 50,
    }).then((value) => {
      resolveCount += 1;
      return value;
    });
    const result = await promise;
    assert.deepStrictEqual(result, []);
    // Give any late event from the timeout-driven destroy a chance to fire; the
    // single-settle guard must keep the resolution count at exactly one.
    await new Promise((res) => setTimeout(res, 50));
    assert.strictEqual(resolveCount, 1);
  } finally {
    if (timer) {
      clearTimeout(timer);
    }
    await srv.close();
  }
});

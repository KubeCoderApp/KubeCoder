import { test } from 'node:test';
import * as assert from 'node:assert';
import * as http from 'node:http';
import type { AddressInfo } from 'node:net';
import { fetchSessions } from '../lib/sessions';

// A server one test owns: the ephemeral port it bound, and the shutdown that lets the
// process exit.
interface StartedServer {
  port: number;
  close(): Promise<void>;
}

// Start an http server on an ephemeral port (listen(0)) with a per-test handler.
// Returns { port, close } — close() shuts the server down so the process exits
// cleanly.
function startServer(handler: http.RequestListener): Promise<StartedServer> {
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

// Capture console.warn across an async read, so both halves of quiet failure are
// assertable: that a real failure names its cause, and that the empty case says
// nothing at all.
async function captureWarn(fn: () => Promise<void>): Promise<string[]> {
  const lines: string[] = [];
  const original = console.warn;
  console.warn = (line: unknown): void => {
    lines.push(String(line));
  };
  try {
    await fn();
  } finally {
    console.warn = original;
  }
  return lines;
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

// TS-02-02 — the empty case, in both shapes: the bare `{}` this surface actually
// sends (`omitempty` drops the zero-length slice) and an explicit empty array.
// Neither is a failure, so neither may warn — a window starting in a pod with no
// sessions must log nothing.
test('returns an empty array, silently, for a bare {} and for { sessions: [] }', async () => {
  const bare = await startServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end('{}');
  });
  try {
    const warnings = await captureWarn(async () => {
      const result = await fetchSessions({ host: '127.0.0.1', port: bare.port });
      assert.deepStrictEqual(result, []);
    });
    assert.deepStrictEqual(warnings, []);
  } finally {
    await bare.close();
  }

  const explicit = await startServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ sessions: [] }));
  });
  try {
    const warnings = await captureWarn(async () => {
      const result = await fetchSessions({ host: '127.0.0.1', port: explicit.port });
      assert.deepStrictEqual(result, []);
    });
    assert.deepStrictEqual(warnings, []);
  } finally {
    await explicit.close();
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

// TS-02-05 — valid JSON that is not a body this surface can carry: a present
// sessions field that is not an array, and a non-object body. Both stay quiet
// failures — [] AND a warning naming the cause.
test('returns [] with a warning for a non-array sessions field or a non-object body', async () => {
  const notArray = await startServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ sessions: 'nope' }));
  });
  try {
    const warnings = await captureWarn(async () => {
      const result = await fetchSessions({ host: '127.0.0.1', port: notArray.port });
      assert.deepStrictEqual(result, []);
    });
    assert.strictEqual(warnings.length, 1);
    assert.match(warnings[0], /non-array sessions field/);
  } finally {
    await notArray.close();
  }

  const notObject = await startServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end('null');
  });
  try {
    const warnings = await captureWarn(async () => {
      const result = await fetchSessions({ host: '127.0.0.1', port: notObject.port });
      assert.deepStrictEqual(result, []);
    });
    assert.strictEqual(warnings.length, 1);
    assert.match(warnings[0], /not a JSON object/);
  } finally {
    await notObject.close();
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
  let timer: NodeJS.Timeout | null = null;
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
    await new Promise<void>((res) => setTimeout(res, 50));
    assert.strictEqual(resolveCount, 1);
  } finally {
    if (timer) {
      clearTimeout(timer);
    }
    await srv.close();
  }
});

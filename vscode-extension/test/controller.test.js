'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const https = require('node:https');
const { EventEmitter } = require('node:events');
const {
  SYNC_MODES,
  readControllerConfig,
  fetchEnvironment,
  requestSync,
} = require('../lib/controller');

// A fake credential. It is a sentinel too: the "never echoed" assertions below check
// that no report carries this string.
const TOKEN = 'fixture-self-action-token';
const ENV_ID = 'kubecodertestrepo-a1b2c3';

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

// A server that records the request it received into `seen` and replies with the
// scripted status and body. `body` is stringified unless it is already a string, so a
// test can script a deliberately undecodable body.
function scriptedServer(status, body, seen) {
  return startServer((req, res) => {
    let raw = '';
    req.setEncoding('utf8');
    req.on('data', (chunk) => {
      raw += chunk;
    });
    req.on('end', () => {
      seen.method = req.method;
      seen.url = req.url;
      seen.authorization = req.headers.authorization;
      seen.accept = req.headers.accept;
      seen.contentType = req.headers['content-type'];
      seen.body = raw;
      const ok = status >= 200 && status < 300;
      res.writeHead(status, {
        'content-type': ok ? 'application/json' : 'application/problem+json',
      });
      res.end(typeof body === 'string' ? body : JSON.stringify(body));
    });
  });
}

function configFor(port, baseUrl) {
  return {
    baseUrl: baseUrl || 'http://127.0.0.1:' + port,
    envId: ENV_ID,
    token: TOKEN,
  };
}

// An environment snapshot as the controller sends it: camelCase, `issues` always
// present. Only a slice of the twenty fields — the client returns the body verbatim,
// so the shape it does not read is carried through untouched.
function environmentBody(issues) {
  return {
    envId: ENV_ID,
    name: 'Test Repo',
    status: 'running',
    statusReason: 'one service is missing',
    issues,
    cleanupPending: false,
  };
}

// A port nothing listens on: bind, then close, so the connect is refused
// deterministically.
async function deadPort() {
  const srv = await startServer(() => {});
  const port = srv.port;
  await srv.close();
  return port;
}

// Spy on http.request to capture the real ClientRequest and count its destroys. The
// single-settle guard's only observable effect is that the teardown runs once however
// many late events arrive — a resolution count cannot see it, since a promise's
// `.then` runs once whatever `resolve()` is called.
async function withRequestSpy(run) {
  const realRequest = http.request;
  const spy = { destroys: 0, req: null };
  http.request = function (target, options) {
    const req = realRequest.call(http, target, options);
    const realDestroy = req.destroy.bind(req);
    req.destroy = function (...args) {
      spy.destroys += 1;
      return realDestroy(...args);
    };
    spy.req = req;
    return req;
  };
  try {
    return await run(spy);
  } finally {
    http.request = realRequest;
  }
}

// --- readControllerConfig -------------------------------------------------------

test('readControllerConfig projects the three variables into a config', () => {
  const result = readControllerConfig({
    KUBECODER_ENVIRONMENT_ID: ENV_ID,
    KUBECODER_CONTROLLER_URL: 'http://kubecoder-controller.kubecoder:8080',
    KUBECODER_ENV_TOKEN: TOKEN,
    UNRELATED: 'ignored',
  });
  assert.deepStrictEqual(result, {
    outcome: 'ok',
    config: {
      envId: ENV_ID,
      baseUrl: 'http://kubecoder-controller.kubecoder:8080',
      token: TOKEN,
    },
  });
});

// CT-21 — each variable absent is named, on its own, without any value.
test('readControllerConfig names the one absent variable', () => {
  const cases = [
    ['KUBECODER_ENVIRONMENT_ID', { KUBECODER_CONTROLLER_URL: 'http://c:8080', KUBECODER_ENV_TOKEN: TOKEN }],
    ['KUBECODER_CONTROLLER_URL', { KUBECODER_ENVIRONMENT_ID: ENV_ID, KUBECODER_ENV_TOKEN: TOKEN }],
    ['KUBECODER_ENV_TOKEN', { KUBECODER_ENVIRONMENT_ID: ENV_ID, KUBECODER_CONTROLLER_URL: 'http://c:8080' }],
  ];
  for (const [absent, env] of cases) {
    assert.deepStrictEqual(readControllerConfig(env), {
      outcome: 'unconfigured',
      missing: [absent],
      reason:
        'the controller is not configured for this pod: ' + absent + ' unset (broken or outdated pod)',
    });
  }
});

// CT-21 — blank is the same state as absent, per variable.
test('readControllerConfig treats a blank variable as absent', () => {
  const cases = [
    ['KUBECODER_ENVIRONMENT_ID', ''],
    ['KUBECODER_CONTROLLER_URL', '   '],
    ['KUBECODER_ENV_TOKEN', '\t\n'],
  ];
  for (const [blanked, blank] of cases) {
    const env = {
      KUBECODER_ENVIRONMENT_ID: ENV_ID,
      KUBECODER_CONTROLLER_URL: 'http://c:8080',
      KUBECODER_ENV_TOKEN: TOKEN,
    };
    env[blanked] = blank;
    assert.deepStrictEqual(readControllerConfig(env), {
      outcome: 'unconfigured',
      missing: [blanked],
      reason:
        'the controller is not configured for this pod: ' +
        blanked +
        ' unset (broken or outdated pod)',
    });
  }
});

test('readControllerConfig names every absent variable in one report', () => {
  assert.deepStrictEqual(readControllerConfig({}), {
    outcome: 'unconfigured',
    missing: ['KUBECODER_ENVIRONMENT_ID', 'KUBECODER_CONTROLLER_URL', 'KUBECODER_ENV_TOKEN'],
    reason:
      'the controller is not configured for this pod: KUBECODER_ENVIRONMENT_ID, ' +
      'KUBECODER_CONTROLLER_URL, KUBECODER_ENV_TOKEN unset (broken or outdated pod)',
  });
});

// CT-21 — a report names variables, never values: the present token's value must not
// ride along with the absent one's name.
test('readControllerConfig never echoes a value it did read', () => {
  const result = readControllerConfig({
    KUBECODER_CONTROLLER_URL: 'http://c:8080',
    KUBECODER_ENV_TOKEN: TOKEN,
  });
  assert.strictEqual(result.outcome, 'unconfigured');
  assert.strictEqual(result.reason.includes(TOKEN), false);
  assert.strictEqual(result.reason.includes('http://c:8080'), false);
});

// --- fetchEnvironment -----------------------------------------------------------

// CT-03 — the read is GET /environments/{envId} bearing the per-env token.
test('fetchEnvironment returns the decoded environment on a 200', async () => {
  const issues = [
    { severity: 'warning', title: 'Service "postgres" was not found in the catalog', detail: null, time: null },
    { severity: 'error', title: 'Secret "openai" is not in the catalog', detail: 'the pod cannot start', time: '2026-07-26T09:00:00Z' },
  ];
  const seen = {};
  const srv = await scriptedServer(200, environmentBody(issues), seen);
  try {
    const result = await fetchEnvironment(configFor(srv.port));
    assert.deepStrictEqual(result, { outcome: 'ok', body: environmentBody(issues) });
    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/environments/' + ENV_ID);
    assert.strictEqual(seen.authorization, 'Bearer ' + TOKEN);
    assert.strictEqual(seen.accept, 'application/json');
  } finally {
    await srv.close();
  }
});

test('fetchEnvironment returns an empty issues list unchanged', async () => {
  const seen = {};
  const srv = await scriptedServer(200, environmentBody([]), seen);
  try {
    const result = await fetchEnvironment(configFor(srv.port));
    assert.deepStrictEqual(result, { outcome: 'ok', body: environmentBody([]) });
  } finally {
    await srv.close();
  }
});

// The base URL is used verbatim — a trailing slash reaches the wire as a doubled
// slash. This assertion is what fails if anything ever normalises the origin.
test('fetchEnvironment concatenates the base URL verbatim, trailing slash included', async () => {
  const seen = {};
  const srv = await scriptedServer(200, environmentBody([]), seen);
  try {
    const result = await fetchEnvironment(configFor(srv.port, 'http://127.0.0.1:' + srv.port + '/'));
    assert.strictEqual(result.outcome, 'ok');
    assert.strictEqual(seen.url, '//environments/' + ENV_ID);
  } finally {
    await srv.close();
  }
});

// The scheme picks the transport: an https origin must not be dialled over http.
test('fetchEnvironment dials an https origin with the https module', async () => {
  const realRequest = https.request;
  const dialled = [];
  https.request = function (target, options) {
    dialled.push({ href: target.href, method: options.method });
    const req = new EventEmitter();
    req.setTimeout = () => {};
    req.destroy = () => {};
    req.write = () => {};
    req.end = () => {
      process.nextTick(() => req.emit('error', new Error('stubbed transport')));
    };
    return req;
  };
  try {
    const result = await fetchEnvironment({
      baseUrl: 'https://kubecoder.home',
      envId: ENV_ID,
      token: TOKEN,
    });
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'request error: stubbed transport',
    });
    assert.deepStrictEqual(dialled, [
      { href: 'https://kubecoder.home/environments/' + ENV_ID, method: 'GET' },
    ]);
  } finally {
    https.request = realRequest;
  }
});

test('fetchEnvironment reports a problem answer with its slug', async () => {
  const problem = {
    type: 'not-found',
    title: 'Environment not found',
    status: 404,
    detail: 'no environment ' + ENV_ID,
  };
  const seen = {};
  const srv = await scriptedServer(404, problem, seen);
  try {
    const result = await fetchEnvironment(configFor(srv.port));
    assert.deepStrictEqual(result, {
      outcome: 'problem',
      status: 404,
      type: 'not-found',
      problem,
    });
  } finally {
    await srv.close();
  }
});

test('fetchEnvironment reports an undecodable body as a named failure', async () => {
  const seen = {};
  const srv = await scriptedServer(200, 'not json at all {', seen);
  try {
    const result = await fetchEnvironment(configFor(srv.port));
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'HTTP 200 with an undecodable body',
    });
  } finally {
    await srv.close();
  }
});

test('fetchEnvironment reports a decodable but non-object 200 body as a failure', async () => {
  const seen = {};
  const srv = await scriptedServer(200, '["not", "an", "environment"]', seen);
  try {
    const result = await fetchEnvironment(configFor(srv.port));
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'HTTP 200 with a non-object body',
    });
  } finally {
    await srv.close();
  }
});

test('fetchEnvironment reports a non-2xx carrying no problem type as a failure', async () => {
  const seen = {};
  const srv = await scriptedServer(502, { message: 'gateway said no' }, seen);
  try {
    const result = await fetchEnvironment(configFor(srv.port));
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'HTTP 502 with no problem type',
    });
  } finally {
    await srv.close();
  }
});

// The timeout tears the request down once; a late 'error' after it must be a no-op.
// The test emits that error itself — whether the destroy emits one depends on how far
// the response got — and counts the teardowns, which is what fails if the
// single-settle guard goes. The emit also proves the 'error' listener survived the
// teardown: an EventEmitter with none throws on `emit`.
test('fetchEnvironment times out and tears down exactly once', async () => {
  let timer = null;
  const srv = await startServer((req, res) => {
    timer = setTimeout(() => {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(environmentBody([])));
    }, 1000);
  });
  try {
    await withRequestSpy(async (spy) => {
      const result = await fetchEnvironment(configFor(srv.port), { timeoutMs: 50 });
      assert.deepStrictEqual(result, { outcome: 'failed', reason: 'timeout after 50ms' });
      assert.strictEqual(spy.destroys, 1);
      spy.req.emit('error', new Error('late error after the timeout'));
      await new Promise((res) => setTimeout(res, 50));
      assert.strictEqual(spy.destroys, 1);
    });
  } finally {
    if (timer) {
      clearTimeout(timer);
    }
    await srv.close();
  }
});

test('fetchEnvironment reports a refused connection as a named failure', async () => {
  const port = await deadPort();
  const result = await fetchEnvironment(configFor(port));
  assert.strictEqual(result.outcome, 'failed');
  assert.strictEqual(result.reason.startsWith('request error: '), true);
  assert.strictEqual(result.reason.includes(TOKEN), false);
});

// Node's own transport errors all carry a `message`, so the fallback for a value that
// does not is driven by emitting one on the real ClientRequest. A message-less error
// still names something in the report rather than resolving an empty cause.
test('fetchEnvironment names a message-less error value by stringifying it', async () => {
  const port = await deadPort();
  await withRequestSpy(async (spy) => {
    const pending = fetchEnvironment(configFor(port));
    spy.req.emit('error', { code: 'ECONNRESET' });
    assert.deepStrictEqual(await pending, {
      outcome: 'failed',
      reason: 'request error: [object Object]',
    });
  });
});

// Node throws while the request is being built for an origin it cannot parse and for
// a scheme it cannot dial. Activation must not throw, so each must come back as a
// named failure — neither an exception nor a rejection.
test('fetchEnvironment reports an unusable base URL as a named failure', async () => {
  for (const baseUrl of ['not a url', 'kubecoder-controller:8080', 'ftp://kubecoder-controller']) {
    const result = await fetchEnvironment({ baseUrl, envId: ENV_ID, token: TOKEN });
    assert.strictEqual(result.outcome, 'failed');
    assert.strictEqual(result.reason.startsWith('request error: '), true);
  }
});

// CT-21 — the same for a token Node refuses as a header value: it fails by name, and
// the value is not in the report.
test('fetchEnvironment reports an unusable token as a named failure without echoing it', async () => {
  const result = await fetchEnvironment({
    baseUrl: 'http://127.0.0.1:44557',
    envId: ENV_ID,
    token: TOKEN + '\nx-injected: 1',
  });
  assert.strictEqual(result.outcome, 'failed');
  assert.strictEqual(result.reason.startsWith('request error: '), true);
  assert.strictEqual(result.reason.includes(TOKEN), false);
});

// A response stream that errors mid-body is the one failure a scripted server cannot
// produce on demand, so the transport is stubbed and the error emitted directly.
test('fetchEnvironment reports a response stream error as a named failure', async () => {
  const realRequest = http.request;
  http.request = function () {
    const req = new EventEmitter();
    req.setTimeout = () => {};
    req.destroy = () => {};
    req.write = () => {};
    req.end = () => {
      process.nextTick(() => {
        const res = new EventEmitter();
        res.setEncoding = () => {};
        res.statusCode = 200;
        req.emit('response', res);
        res.emit('error', new Error('stream failed mid-body'));
      });
    };
    return req;
  };
  try {
    const result = await fetchEnvironment(configFor(44557));
    assert.deepStrictEqual(result, { outcome: 'failed', reason: 'response stream error' });
  } finally {
    http.request = realRequest;
  }
});

// --- requestSync ----------------------------------------------------------------

test('SYNC_MODES carries the three wire values', () => {
  assert.deepStrictEqual({ ...SYNC_MODES }, {
    safe: 'safe-sync',
    partial: 'partial-sync',
    full: 'full-sync',
  });
});

// CT-11 — each mode as it appears on the wire, on the env's own sync route.
test('requestSync posts the mode and nothing else, for each of the three modes', async () => {
  for (const mode of ['safe-sync', 'partial-sync', 'full-sync']) {
    const seen = {};
    const srv = await scriptedServer(
      200,
      { mode, repos: [], restartReason: null, restartPerformed: false },
      seen
    );
    try {
      const result = await requestSync(configFor(srv.port), mode);
      assert.strictEqual(result.outcome, 'ok');
      assert.strictEqual(seen.method, 'POST');
      assert.strictEqual(seen.url, '/environments/' + ENV_ID + '/sync');
      assert.strictEqual(seen.authorization, 'Bearer ' + TOKEN);
      assert.strictEqual(seen.contentType, 'application/json');
      assert.strictEqual(seen.body, '{"mode":"' + mode + '"}');
    } finally {
      await srv.close();
    }
  }
});

// CT-11 — a mode outside the three wire values never reaches the wire. An absent one
// would be dropped from the body, and the controller answers a body-less POST with a
// safe-sync: a 200 for a sync nobody asked for.
test('requestSync refuses a mode outside the three wire values without dialling', async () => {
  const seen = {};
  const srv = await scriptedServer(200, { mode: 'safe-sync' }, seen);
  try {
    for (const mode of [undefined, null, 'full', 'FULL-SYNC']) {
      assert.deepStrictEqual(await requestSync(configFor(srv.port), mode), {
        outcome: 'failed',
        reason: 'not a sync mode: ' + String(mode),
      });
    }
    assert.deepStrictEqual(seen, {});
  } finally {
    await srv.close();
  }
});

test('requestSync returns the decoded sync result on a 200', async () => {
  const body = {
    mode: 'full-sync',
    repos: [{ path: 'Lib', outcome: 'cloned' }],
    restartReason: 'the service sidecars and the exposed ports changed',
    restartPerformed: true,
  };
  const seen = {};
  const srv = await scriptedServer(200, body, seen);
  try {
    const result = await requestSync(configFor(srv.port), SYNC_MODES.full);
    assert.deepStrictEqual(result, { outcome: 'ok', body });
  } finally {
    await srv.close();
  }
});

// CT-12 — the restart refusal reaches the caller as its slug, with the reason intact.
test('requestSync hands back the restart-required slug and its restartReason', async () => {
  const problem = {
    type: 'restart-required',
    title: 'Restart required',
    status: 409,
    detail: 'the manifest changes need a pod restart',
    restartReason: 'the service sidecars, the secret mappings and the tool sidecars changed',
  };
  const seen = {};
  const srv = await scriptedServer(409, problem, seen);
  try {
    const result = await requestSync(configFor(srv.port), SYNC_MODES.safe);
    assert.deepStrictEqual(result, {
      outcome: 'problem',
      status: 409,
      type: 'restart-required',
      problem,
    });
    assert.strictEqual(
      result.problem.restartReason,
      'the service sidecars, the secret mappings and the tool sidecars changed'
    );
  } finally {
    await srv.close();
  }
});

// CT-12 — the other 409 on this route is a different slug, so the status code alone
// cannot discriminate: it must arrive distinguishable from the refusal above.
test('requestSync distinguishes a 409 on another slug from the restart refusal', async () => {
  const problem = {
    type: 'conflict',
    title: 'Environment is not running',
    status: 409,
    detail: 'environment is not running',
  };
  const seen = {};
  const srv = await scriptedServer(409, problem, seen);
  try {
    const result = await requestSync(configFor(srv.port), SYNC_MODES.safe);
    assert.deepStrictEqual(result, {
      outcome: 'problem',
      status: 409,
      type: 'conflict',
      problem,
    });
    assert.notStrictEqual(result.type, 'restart-required');
  } finally {
    await srv.close();
  }
});

test('requestSync hands back a non-409 problem with its own slug', async () => {
  const problem = {
    type: 'secret-catalog-unavailable',
    title: 'Secret catalog unavailable',
    status: 503,
    detail: 'the catalog Secret could not be read',
  };
  const seen = {};
  const srv = await scriptedServer(503, problem, seen);
  try {
    const result = await requestSync(configFor(srv.port), SYNC_MODES.safe);
    assert.deepStrictEqual(result, {
      outcome: 'problem',
      status: 503,
      type: 'secret-catalog-unavailable',
      problem,
    });
    assert.notStrictEqual(result.type, 'restart-required');
  } finally {
    await srv.close();
  }
});

// CT-21 — a failed sync carries a named cause, and the token is not in it.
test('requestSync reports a transport failure with a named cause and no token', async () => {
  const port = await deadPort();
  const result = await requestSync(configFor(port), SYNC_MODES.safe);
  assert.strictEqual(result.outcome, 'failed');
  assert.strictEqual(result.reason.startsWith('request error: '), true);
  assert.strictEqual(result.reason.includes(TOKEN), false);
});

test('requestSync times out and tears down exactly once', async () => {
  let timer = null;
  const srv = await startServer((req, res) => {
    req.resume();
    timer = setTimeout(() => {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end('{}');
    }, 1000);
  });
  try {
    await withRequestSpy(async (spy) => {
      const result = await requestSync(configFor(srv.port), SYNC_MODES.full, { timeoutMs: 50 });
      assert.deepStrictEqual(result, { outcome: 'failed', reason: 'timeout after 50ms' });
      assert.strictEqual(spy.destroys, 1);
      spy.req.emit('error', new Error('late error after the timeout'));
      await new Promise((res) => setTimeout(res, 50));
      assert.strictEqual(spy.destroys, 1);
    });
  } finally {
    if (timer) {
      clearTimeout(timer);
    }
    await srv.close();
  }
});

test('requestSync reports an undecodable problem body as a named failure', async () => {
  const seen = {};
  const srv = await scriptedServer(409, '<html>gateway page</html>', seen);
  try {
    const result = await requestSync(configFor(srv.port), SYNC_MODES.safe);
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'HTTP 409 with an undecodable body',
    });
  } finally {
    await srv.close();
  }
});

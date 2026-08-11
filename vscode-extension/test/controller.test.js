'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const https = require('node:https');
const { EventEmitter } = require('node:events');
const {
  readControllerConfig,
  fetchEnvironment,
  requestRestart,
  requestStop,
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

// --- requestRestart / requestStop ------------------------------------------------

// The two lifecycle verbs are one call on two routes, so every shape below is asserted
// for both: nothing but the path distinguishes them at this layer.
const LIFECYCLE_VERBS = [
  { name: 'requestRestart', call: requestRestart, path: '/restart' },
  { name: 'requestStop', call: requestStop, path: '/stop' },
];

// Request-less is the contract, not an omission: the verb IS the whole request. A body
// here would be a request model the route does not have, and the absent content-type is
// what says none was written.
for (const verb of LIFECYCLE_VERBS) {
  test(verb.name + ' POSTs the env-scoped route with no body at all', async () => {
    const seen = {};
    const srv = await scriptedServer(202, environmentBody([]), seen);
    try {
      const result = await verb.call(configFor(srv.port));
      assert.strictEqual(result.outcome, 'ok');
      assert.strictEqual(seen.method, 'POST');
      assert.strictEqual(seen.url, '/environments/' + ENV_ID + verb.path);
      assert.strictEqual(seen.authorization, 'Bearer ' + TOKEN);
      assert.strictEqual(seen.accept, 'application/json');
      assert.strictEqual(seen.contentType, undefined);
      assert.strictEqual(seen.body, '');
    } finally {
      await srv.close();
    }
  });
}

// Restart always answers 202; stop answers 200 when the env was already stopped. Both
// are acceptance, and the body — the Environment — comes back verbatim for a caller
// that wants it.
for (const verb of LIFECYCLE_VERBS) {
  for (const status of [200, 202]) {
    test(verb.name + ' treats a ' + status + ' as acceptance and returns the body verbatim', async () => {
      const body = environmentBody([]);
      const seen = {};
      const srv = await scriptedServer(status, body, seen);
      try {
        assert.deepStrictEqual(await verb.call(configFor(srv.port)), { outcome: 'ok', body });
      } finally {
        await srv.close();
      }
    });
  }
}

// The refusals a restart can answer with, each arriving as its own slug with the whole
// document intact — the 422 is the composition error the dev has to read, so its detail
// must survive the decode.
const REFUSALS = [
  {
    status: 422,
    problem: {
      type: 'validation-error',
      title: '.kubecoder/config.yaml is invalid',
      status: 422,
      detail: "manifest failed validation: tools.0.name: 'dev' is reserved",
    },
  },
  {
    status: 409,
    problem: {
      type: 'conflict',
      title: 'Environment is not running',
      status: 409,
      detail: 'environment is not running',
    },
  },
  {
    status: 409,
    problem: {
      type: 'admission-blocked',
      title: 'No node can admit the environment',
      status: 409,
      detail: 'the node has no room for this environment',
    },
  },
  {
    status: 503,
    problem: {
      type: 'secret-catalog-unavailable',
      title: 'Secret catalog unavailable',
      status: 503,
      detail: 'the catalog Secret could not be read',
    },
  },
];

for (const verb of LIFECYCLE_VERBS) {
  test(verb.name + ' hands back every refusal as its slug, document intact', async () => {
    for (const refusal of REFUSALS) {
      const seen = {};
      const srv = await scriptedServer(refusal.status, refusal.problem, seen);
      try {
        assert.deepStrictEqual(await verb.call(configFor(srv.port)), {
          outcome: 'problem',
          status: refusal.status,
          type: refusal.problem.type,
          problem: refusal.problem,
        });
      } finally {
        await srv.close();
      }
    }
  });
}

// CT-21 — a failed call carries a named cause, and the token is not in it.
test('requestRestart reports a transport failure with a named cause and no token', async () => {
  const port = await deadPort();
  const result = await requestRestart(configFor(port));
  assert.strictEqual(result.outcome, 'failed');
  assert.strictEqual(result.reason.startsWith('request error: '), true);
  assert.strictEqual(result.reason.includes(TOKEN), false);
});

test('requestRestart times out and tears down exactly once', async () => {
  let timer = null;
  const srv = await startServer((req, res) => {
    req.resume();
    timer = setTimeout(() => {
      res.writeHead(202, { 'content-type': 'application/json' });
      res.end('{}');
    }, 1000);
  });
  try {
    await withRequestSpy(async (spy) => {
      const result = await requestRestart(configFor(srv.port), { timeoutMs: 50 });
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

test('requestStop reports an undecodable problem body as a named failure', async () => {
  const seen = {};
  const srv = await scriptedServer(409, '<html>gateway page</html>', seen);
  try {
    const result = await requestStop(configFor(srv.port));
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'HTTP 409 with an undecodable body',
    });
  } finally {
    await srv.close();
  }
});

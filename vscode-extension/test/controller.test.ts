import { test } from 'node:test';
import * as assert from 'node:assert';
import { EventEmitter } from 'node:events';
import type {
  ClientRequest,
  IncomingMessage,
  OutgoingHttpHeaders,
  RequestListener,
  RequestOptions,
} from 'node:http';
import type { AddressInfo } from 'node:net';
import type { EnvIssue, Environment, Problem } from '../contracts/contracts';
import type {
  ControllerCallOptions,
  ControllerConfig,
  ControllerOutcome,
} from '../lib/controller';
import {
  readControllerConfig,
  openEnvStateRequest,
  requestRestart,
  requestStop,
} from '../lib/controller';

// Both transports are bound through `require` rather than `import * as`: the tests below
// REPLACE `request` for the length of one test, and TypeScript holds the members of an ES
// module namespace import read-only. It is the route test/support/harness.ts takes to
// Node's module loader for the same reason.
const http: typeof import('node:http') = require('node:http');
const https: typeof import('node:https') = require('node:https');

// A fake credential. It is a sentinel too: the "never echoed" assertions below check
// that no report carries this string.
const TOKEN = 'fixture-self-action-token';
const ENV_ID = 'kubecodertestrepo-a1b2c3';

// A server one test owns: the ephemeral port it bound, and the shutdown that lets the
// process exit.
interface StartedServer {
  port: number;
  close(): Promise<void>;
}

// What a scripted server records off the request it received. Every member is optional
// because the recording is what a test then asserts, absences included: an undefined
// `contentType` is how "no body was written" is stated.
interface SeenRequest {
  method?: string;
  url?: string;
  authorization?: string;
  accept?: string;
  contentType?: string;
  body?: string;
}

// Start an http server on an ephemeral port (listen(0)) with a per-test handler.
// Returns { port, close } — close() shuts the server down so the process exits
// cleanly.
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

// A server that records the request it received into `seen` and replies with the
// scripted status and body. `body` is stringified unless it is already a string, so a
// test can script a deliberately undecodable body.
function scriptedServer(status: number, body: unknown, seen: SeenRequest): Promise<StartedServer> {
  return startServer((req, res) => {
    let raw = '';
    req.setEncoding('utf8');
    req.on('data', (chunk: string) => {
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

function configFor(port: number, baseUrl?: string): ControllerConfig {
  return {
    baseUrl: baseUrl || 'http://127.0.0.1:' + port,
    envId: ENV_ID,
    token: TOKEN,
  };
}

// An environment snapshot as the controller sends it: camelCase, `issues` always
// present. Only a slice of the twenty fields — the client returns the body verbatim,
// so the shape it does not read is carried through untouched. The slice is projected
// off the generated declaration, so a contract rename breaks the compile rather than
// the fixture.
type EnvironmentBody = Pick<
  Environment,
  'envId' | 'name' | 'status' | 'statusReason' | 'cleanupPending'
> &
  Required<Pick<Environment, 'issues'>>;

function environmentBody(issues: EnvIssue[]): EnvironmentBody {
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
async function deadPort(): Promise<number> {
  const srv = await startServer(() => {});
  const port = srv.port;
  await srv.close();
  return port;
}

// A replacement for `http.request` / `https.request`. The platform declares each of them
// twice over — (origin-or-options, callback) and (url, options, callback) — so a
// replacement has to accept what either form passes; dialledCall() narrows that back to
// the one form lib/controller.ts dials.
type RequestReplacement = (
  target: string | URL | RequestOptions,
  options?: RequestOptions | ((res: IncomingMessage) => void)
) => ClientRequest;

// `RequestOptions.headers` also admits the raw-header array form (`['accept', '...']`),
// which lib/controller.ts never builds and which Array.isArray's own guard does not
// remove from the union, a readonly array not being an `any[]`.
function isHeaderObject(headers: RequestOptions['headers']): headers is OutgoingHttpHeaders {
  return headers !== undefined && !Array.isArray(headers);
}

// The call lib/controller.ts dials, recovered from what the platform's wider signature
// admits: a parsed URL, an options object, and headers as an object. Narrowing here by
// assertion rather than by a cast is what keeps every read off a dialled call checked;
// the other form fails by name here.
interface DialledCall {
  target: URL;
  options: RequestOptions;
  headers: OutgoingHttpHeaders;
}

function dialledCall(
  target: string | URL | RequestOptions,
  options?: RequestOptions | ((res: IncomingMessage) => void)
): DialledCall {
  assert.ok(target instanceof URL, 'the client dials a parsed URL');
  assert.ok(options !== undefined && typeof options !== 'function', 'the client dials with options');
  const headers = options.headers;
  assert.ok(isHeaderObject(headers), 'the client dials with a header object');
  return { target, options, headers };
}

// A stand-in for the object a transport hands back. Beyond the emitter's own `on` and
// `removeListener`, lib/controller.ts drives four members on a request — `setTimeout`,
// `destroy`, `write` and `end` — and these are all of them; a test scripts its transport
// by replacing `end`.
interface StubRequest extends EventEmitter {
  setTimeout(ms: number, listener: () => void): void;
  destroy(): void;
  write(chunk: string): void;
  end(): void;
}

function stubRequest(): StubRequest {
  return Object.assign(new EventEmitter(), {
    setTimeout: () => {},
    destroy: () => {},
    write: () => {},
    end: () => {},
  });
}

// The one point where a stand-in meets the platform's declared return type. ClientRequest
// is a class over a live socket, so nothing built here can be an instance of one; this
// assertion compiles only because ClientRequest is assignable to StubRequest — the
// stand-in offers nothing the real request does not. That the client reaches nothing
// BEYOND those members is witnessed by lib/controller.ts's own uses.
function asClientRequest(stub: StubRequest): ClientRequest {
  return stub as ClientRequest;
}

// A stand-in for the response, which reaches lib/controller.ts through EventEmitter#emit
// — whose arguments the platform types as `any`, so nothing asserts this into an
// IncomingMessage. What the client reads off one is the status and the encoding it sets,
// beside the 'data' / 'end' / 'error' the emitter carries.
interface StubResponse extends EventEmitter {
  statusCode: number;
  setEncoding(encoding: string): void;
}

function stubResponse(statusCode: number): StubResponse {
  return Object.assign(new EventEmitter(), { statusCode, setEncoding: () => {} });
}

// What the transport spy below records: how many times the request was destroyed, and
// the request itself, which exists only once the client has dialled.
interface RequestSpy {
  destroys: number;
  req: ClientRequest | null;
}

// Spy on http.request to capture the real ClientRequest and count its destroys. The
// single-settle guard's only observable effect is that the teardown runs once however
// many late events arrive — a resolution count cannot see it, since a promise's
// `.then` runs once whatever `resolve()` is called.
async function withRequestSpy<T>(run: (spy: RequestSpy) => Promise<T>): Promise<T> {
  const realRequest = http.request;
  const spy: RequestSpy = { destroys: 0, req: null };
  const spyRequest: RequestReplacement = (target, options) => {
    const dialled = dialledCall(target, options);
    const req = realRequest.call(http, dialled.target, dialled.options);
    const realDestroy = req.destroy.bind(req);
    req.destroy = (error?: Error): ClientRequest => {
      spy.destroys += 1;
      return realDestroy(error);
    };
    spy.req = req;
    return req;
  };
  http.request = spyRequest;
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
  const cases: Array<[string, NodeJS.ProcessEnv]> = [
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
  const cases: Array<[string, string]> = [
    ['KUBECODER_ENVIRONMENT_ID', ''],
    ['KUBECODER_CONTROLLER_URL', '   '],
    ['KUBECODER_ENV_TOKEN', '\t\n'],
  ];
  for (const [blanked, blank] of cases) {
    const env: NodeJS.ProcessEnv = {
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

// --- the shared call machinery, over one verb -------------------------------------

// Every shape below is the machinery every call shares — the origin, the transport,
// the decode and the named failures — driven through one verb, since nothing about them
// is the verb's.
//
// The base URL is used verbatim — a trailing slash reaches the wire as a doubled
// slash. This assertion is what fails if anything ever normalises the origin.
test('requestRestart concatenates the base URL verbatim, trailing slash included', async () => {
  const seen: SeenRequest = {};
  const srv = await scriptedServer(200, environmentBody([]), seen);
  try {
    const result = await requestRestart(configFor(srv.port, 'http://127.0.0.1:' + srv.port + '/'));
    assert.strictEqual(result.outcome, 'ok');
    assert.strictEqual(seen.url, '//environments/' + ENV_ID + '/restart');
  } finally {
    await srv.close();
  }
});

// The scheme picks the transport: an https origin must not be dialled over http.
test('requestRestart dials an https origin with the https module', async () => {
  const realRequest = https.request;
  const dialled: Array<{ href: string; method?: string }> = [];
  const stubbedTransport: RequestReplacement = (target, options) => {
    const call = dialledCall(target, options);
    dialled.push({ href: call.target.href, method: call.options.method });
    const req = stubRequest();
    req.end = (): void => {
      process.nextTick(() => req.emit('error', new Error('stubbed transport')));
    };
    return asClientRequest(req);
  };
  https.request = stubbedTransport;
  try {
    const result = await requestRestart({
      baseUrl: 'https://kubecoder.home',
      envId: ENV_ID,
      token: TOKEN,
    });
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'request error: stubbed transport',
    });
    assert.deepStrictEqual(dialled, [
      { href: 'https://kubecoder.home/environments/' + ENV_ID + '/restart', method: 'POST' },
    ]);
  } finally {
    https.request = realRequest;
  }
});

test('requestRestart reports a problem answer with its slug', async () => {
  const problem: Problem = {
    type: 'not-found',
    title: 'Environment not found',
    status: 404,
    detail: 'no environment ' + ENV_ID,
  };
  const seen: SeenRequest = {};
  const srv = await scriptedServer(404, problem, seen);
  try {
    const result = await requestRestart(configFor(srv.port));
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

test('requestRestart reports an undecodable body as a named failure', async () => {
  const seen: SeenRequest = {};
  const srv = await scriptedServer(202, 'not json at all {', seen);
  try {
    const result = await requestRestart(configFor(srv.port));
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'HTTP 202 with an undecodable body',
    });
  } finally {
    await srv.close();
  }
});

test('requestRestart reports a decodable but non-object 2xx body as a failure', async () => {
  const seen: SeenRequest = {};
  const srv = await scriptedServer(202, '["not", "an", "environment"]', seen);
  try {
    const result = await requestRestart(configFor(srv.port));
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'HTTP 202 with a non-object body',
    });
  } finally {
    await srv.close();
  }
});

test('requestRestart reports a non-2xx carrying no problem type as a failure', async () => {
  const seen: SeenRequest = {};
  const srv = await scriptedServer(502, { message: 'gateway said no' }, seen);
  try {
    const result = await requestRestart(configFor(srv.port));
    assert.deepStrictEqual(result, {
      outcome: 'failed',
      reason: 'HTTP 502 with no problem type',
    });
  } finally {
    await srv.close();
  }
});



// Node's own transport errors all carry a `message`, so the fallback for a value that
// does not is driven by emitting one on the real ClientRequest. A message-less error
// still names something in the report rather than resolving an empty cause.
test('requestRestart names a message-less error value by stringifying it', async () => {
  const port = await deadPort();
  await withRequestSpy(async (spy) => {
    const pending = requestRestart(configFor(port));
    assert.ok(spy.req, 'the client dialled through the spy');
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
test('requestRestart reports an unusable base URL as a named failure', async () => {
  for (const baseUrl of ['not a url', 'kubecoder-controller:8080', 'ftp://kubecoder-controller']) {
    const result = await requestRestart({ baseUrl, envId: ENV_ID, token: TOKEN });
    assert.strictEqual(result.outcome, 'failed');
    assert.strictEqual(result.reason.startsWith('request error: '), true);
  }
});

// CT-21 — the same for a token Node refuses as a header value: it fails by name, and
// the value is not in the report.
test('requestRestart reports an unusable token as a named failure without echoing it', async () => {
  const result = await requestRestart({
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
test('requestRestart reports a response stream error as a named failure', async () => {
  const realRequest = http.request;
  const stubbedTransport: RequestReplacement = () => {
    const req = stubRequest();
    req.end = (): void => {
      process.nextTick(() => {
        const res = stubResponse(200);
        req.emit('response', res);
        res.emit('error', new Error('stream failed mid-body'));
      });
    };
    return asClientRequest(req);
  };
  http.request = stubbedTransport;
  try {
    const result = await requestRestart(configFor(44557));
    assert.deepStrictEqual(result, { outcome: 'failed', reason: 'response stream error' });
  } finally {
    http.request = realRequest;
  }
});

// --- requestRestart / requestStop ------------------------------------------------

// The two lifecycle verbs are one call on two routes, so every shape below is asserted
// for both: nothing but the path distinguishes them at this layer.
interface LifecycleVerb {
  name: string;
  call: (config: ControllerConfig, options?: ControllerCallOptions) => Promise<ControllerOutcome>;
  path: string;
}

const LIFECYCLE_VERBS: LifecycleVerb[] = [
  { name: 'requestRestart', call: requestRestart, path: '/restart' },
  { name: 'requestStop', call: requestStop, path: '/stop' },
];

// Request-less is the contract, not an omission: the verb IS the whole request. A body
// here would be a request model the route does not have, and the absent content-type is
// what says none was written.
for (const verb of LIFECYCLE_VERBS) {
  test(verb.name + ' POSTs the env-scoped route with no body at all', async () => {
    const seen: SeenRequest = {};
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
      const seen: SeenRequest = {};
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
const REFUSALS: Array<{ status: number; problem: Problem }> = [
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
      const seen: SeenRequest = {};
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
  let timer: NodeJS.Timeout | null = null;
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
      assert.ok(spy.req, 'the client dialled through the spy');
      spy.req.emit('error', new Error('late error after the timeout'));
      await new Promise<void>((res) => setTimeout(res, 50));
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
  const seen: SeenRequest = {};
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

// --- openEnvStateRequest ----------------------------------------------------------

// Node sets `timeout` on a ClientRequest only when the request was BUILT with one
// (`http.request({ ..., timeout })`); a bare request carries no such property at all, and
// @types/node declares none. This is the shape the read below states its absence against.
interface RequestTimeout {
  timeout?: number;
}

// The stream's request, opened and not sent: what this owns is the surface-① envelope —
// this env's own state route, the bearer, and the SSE accept — while the response, the
// reconnect and the teardown belong to lib/events.ts.
test('openEnvStateRequest builds a GET on this env\'s state route bearing the token', async () => {
  const seen: SeenRequest = {};
  const srv = await startServer((req, res) => {
    seen.method = req.method;
    seen.url = req.url;
    seen.authorization = req.headers.authorization;
    seen.accept = req.headers.accept;
    seen.contentType = req.headers['content-type'];
    res.writeHead(200, { 'content-type': 'text/event-stream' });
    res.end();
  });
  try {
    const req: ClientRequest & RequestTimeout = openEnvStateRequest(configFor(srv.port));
    // No timeout: an idle stream is a healthy one, and the controller's keepalive
    // comment lines are what keep it inside the ingress read timeout.
    assert.strictEqual(req.timeout, undefined);
    await new Promise<void>((resolve) => {
      req.on('response', (res) => {
        res.resume();
        res.on('end', resolve);
      });
      req.end();
    });
    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/environments/' + ENV_ID + '/state');
    assert.strictEqual(seen.authorization, 'Bearer ' + TOKEN);
    assert.strictEqual(seen.accept, 'text/event-stream');
    assert.strictEqual(seen.contentType, undefined);
  } finally {
    await srv.close();
  }
});

// The scheme picks the transport here too: an https origin must not be dialled over
// http, and the origin is concatenated verbatim like every other call's.
test('openEnvStateRequest dials an https origin with the https module, verbatim', () => {
  const realRequest = https.request;
  const dialled: Array<{ href: string; method?: string; accept?: string | string[] }> = [];
  const stubbedTransport: RequestReplacement = (target, options) => {
    const call = dialledCall(target, options);
    dialled.push({ href: call.target.href, method: call.options.method, accept: call.headers.accept });
    return asClientRequest(stubRequest());
  };
  https.request = stubbedTransport;
  try {
    openEnvStateRequest({ baseUrl: 'https://kubecoder.home/', envId: ENV_ID, token: TOKEN });
    assert.deepStrictEqual(dialled, [
      {
        href: 'https://kubecoder.home//environments/' + ENV_ID + '/state',
        method: 'GET',
        accept: 'text/event-stream',
      },
    ]);
  } finally {
    https.request = realRequest;
  }
});

// Unlike the calls, this one THROWS what Node throws — the SSE reader absorbs it as a
// dial failure and retries, so a broken pod keeps trying rather than losing its only
// state path. The token is not in what is thrown.
test('openEnvStateRequest throws on an origin or a token Node refuses', () => {
  for (const baseUrl of ['not a url', 'kubecoder-controller:8080', 'ftp://kubecoder-controller']) {
    assert.throws(() => openEnvStateRequest({ baseUrl, envId: ENV_ID, token: TOKEN }));
  }
  try {
    openEnvStateRequest({
      baseUrl: 'http://127.0.0.1:44557',
      envId: ENV_ID,
      token: TOKEN + '\nx-injected: 1',
    });
    assert.fail('an unusable token must throw');
  } catch (err) {
    assert.ok(err instanceof Error);
    assert.strictEqual(String(err.message).includes(TOKEN), false);
  }
});

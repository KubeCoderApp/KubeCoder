import { test } from 'node:test';
import * as assert from 'node:assert';
import type { RequestListener, ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import type { Environment, EnvironmentListResponse, Problem } from '../contracts/contracts';
import type { ControllerConfig, ControllerOutcome } from '../lib/controller';
import {
  connectFleetStream,
  createEnvironment,
  deleteTimer,
  enrollClient,
  failureCause,
  listEnvironments,
  listRecentRepos,
  listSessionCwds,
  readCapacity,
  readControllerConfig,
  readControllerOrigin,
  readEnrollment,
  readSshOpenLink,
  readTunnelOpenLink,
  runTimer,
  searchRepos,
  startSession,
  stopSession,
} from '../lib/controller';
import type { SseFrame } from '../lib/sse';

const http: typeof import('node:http') = require('node:http');

// A fabricated credential, and the sentinel every "never echoed" assertion below looks for.
const CREDENTIAL = 'fixture-client-credential';

// A server one test owns: the ephemeral port it bound, and the shutdown that lets the process
// exit.
interface StartedServer {
  port: number;
  close(): Promise<void>;
}

// What a scripted server records off the request it received. Every member is optional because
// the recording is what a test then asserts, absences included: an undefined `contentType` is how
// "no body was written" is stated.
interface SeenRequest {
  method?: string;
  url?: string;
  authorization?: string;
  accept?: string;
  contentType?: string;
  // The request body as it crossed the socket, or undefined where none was written.
  payload?: string;
}

function startServer(handler: RequestListener): Promise<StartedServer> {
  return new Promise<StartedServer>((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, '127.0.0.1', () => {
      // A listening TCP server's address() is an AddressInfo; the union in the platform types is
      // the Unix-socket half of the same call.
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

// A server that records the request it received into `seen` and replies with the scripted status
// and body. `body` is stringified unless it is already a string, so a test can script a
// deliberately undecodable one.
function scriptedServer(status: number, body: unknown, seen: SeenRequest): Promise<StartedServer> {
  return startServer((req, res) => {
    let payload = '';
    req.setEncoding('utf8');
    req.on('data', (chunk: string) => {
      payload += chunk;
    });
    req.on('end', () => {
      seen.payload = payload === '' ? undefined : payload;
      seen.method = req.method;
      seen.url = req.url;
      seen.authorization = req.headers.authorization;
      seen.accept = req.headers.accept;
      seen.contentType = req.headers['content-type'];
      const ok = status >= 200 && status < 300;
      res.writeHead(status, {
        'content-type': ok ? 'application/json' : 'application/problem+json',
      });
      res.end(typeof body === 'string' ? body : JSON.stringify(body));
    });
  });
}

// A server that answers with a status and a set of headers and no body at all — what both `open`
// routes do. The `307` carries the worker's deep link in `Location`; the `404` carries nothing.
function redirectServer(
  status: number,
  headers: Record<string, string>,
  seen: SeenRequest
): Promise<StartedServer> {
  return startServer((req, res) => {
    req.resume();
    req.on('end', () => {
      seen.method = req.method;
      seen.url = req.url;
      seen.authorization = req.headers.authorization;
      res.writeHead(status, headers);
      res.end();
    });
  });
}

function configFor(port: number, baseUrl?: string): ControllerConfig {
  return { baseUrl: baseUrl || 'http://127.0.0.1:' + port, credential: CREDENTIAL };
}

// An environment as the controller lists it: a slice of its fields, projected off the
// generated declaration so a contract rename breaks the compile rather than the fixture. The
// client hands the decoded body back verbatim, so what it does not read rides through untouched.
type EnvironmentBody = Pick<Environment, 'envId' | 'name' | 'status'>;

const FLEET: { items: EnvironmentBody[] } = {
  items: [{ envId: 'kubecodertestrepo-a1b2c3', name: null, status: 'running' }],
};

// The setting and the secret, projected into what a call needs.
test('a configured URL and a held credential make a config', () => {
  const read = readControllerConfig('https://kubecoder.home', CREDENTIAL);
  assert.deepStrictEqual(read, {
    outcome: 'ok',
    config: { baseUrl: 'https://kubecoder.home', credential: CREDENTIAL },
  });
});

// The origin is typed into a settings box rather than composed by the controller, so the two ways
// a human writes it that a raw concatenation would break are taken off here — and nothing else
// is: no scheme is inferred and no host is guessed.
test('a typed origin is taken with its trailing slashes and spacing off', () => {
  const typedForms = [
    'https://kubecoder.home/',
    'https://kubecoder.home//',
    '  https://kubecoder.home  ',
  ];
  for (const typed of typedForms) {
    const read = readControllerConfig(typed, CREDENTIAL);
    const origin = read.outcome === 'ok' && read.config.baseUrl;
    assert.strictEqual(origin, 'https://kubecoder.home', typed);
  }
});

// A missing half is a state in which no request can be made, not a request failure. The report
// names what is absent by role and never a value — the credential is not echoed into it.
test('a missing URL or credential is reported by name, never by value', () => {
  const noUrl = readControllerConfig('   ', CREDENTIAL);
  assert.strictEqual(noUrl.outcome, 'unconfigured');
  assert.deepStrictEqual(noUrl.outcome === 'unconfigured' && noUrl.missing, [
    'no controller URL is configured',
  ]);
  assert.ok(!JSON.stringify(noUrl).includes(CREDENTIAL), 'the credential was echoed');

  const noCredential = readControllerConfig('https://kubecoder.home', undefined);
  assert.deepStrictEqual(noCredential.outcome === 'unconfigured' && noCredential.missing, [
    'this machine holds no credential',
  ]);

  const neither = readControllerConfig(undefined, '');
  assert.deepStrictEqual(neither.outcome === 'unconfigured' && neither.missing, [
    'no controller URL is configured',
    'this machine holds no credential',
  ]);
});

test('the fleet read is a GET carrying the credential as a bearer', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(200, FLEET, seen);
  try {
    const outcome = await listEnvironments(configFor(server.port));

    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, FLEET);
    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/environments');
    assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
    assert.strictEqual(seen.accept, 'application/json');
    // A request-less GET writes no body, so it declares no content type.
    assert.strictEqual(seen.contentType, undefined);
  } finally {
    await server.close();
  }
});

// The launch-cwd candidates the create-session picker is built from (D104).
test('the launch-cwd read is a GET on the environment candidates', async () => {
  const seen: SeenRequest = {};
  const cwds = {
    cwds: ['DesignAssistant', 'DesignAssistant/docs'],
    configuredCwd: 'DesignAssistant',
  };
  const server = await scriptedServer(200, cwds, seen);
  try {
    const outcome = await listSessionCwds(configFor(server.port), 'env-a');

    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, cwds);
    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/environments/env-a/sessions/cwds');
    assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
  } finally {
    await server.close();
  }
});

// The start's body is OPTIONAL, and its ABSENCE is the contract's own cwd-less start — the worker
// launches in the environment's configured cwd. An unchosen folder therefore writes no body at
// all, not `{}` and not `{"cwd": null}`, either of which would be a different request.
test('a session start with no folder writes no body at all', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(200, { name: 'claude-2', state: 'running', sessionId: '' }, seen);
  try {
    const outcome = await startSession(configFor(server.port), 'env-a', undefined);

    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, {
      name: 'claude-2',
      state: 'running',
      sessionId: '',
    });
    assert.strictEqual(seen.method, 'POST');
    assert.strictEqual(seen.url, '/environments/env-a/sessions');
    assert.strictEqual(seen.payload, undefined);
    assert.strictEqual(seen.contentType, undefined);
  } finally {
    await server.close();
  }
});

// A chosen folder crosses verbatim: the controller forwards it for the worker to resolve through
// its single rule (D091), so nothing here rewrites one.
test('a chosen folder is posted as the start body', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(200, { name: 'claude-2', state: 'running', sessionId: '' }, seen);
  try {
    await startSession(configFor(server.port), 'env-a', 'DesignAssistant/docs');

    assert.strictEqual(seen.payload, JSON.stringify({ cwd: 'DesignAssistant/docs' }));
    assert.strictEqual(seen.contentType, 'application/json');
  } finally {
    await server.close();
  }
});

// The end of a session answers `204` with NO body. A body-decoding route would read that as an
// undecodable answer, so the decoder is what tells the two apart.
test('a session stop is a DELETE whose empty 204 is the answer', async () => {
  const seen: SeenRequest = {};
  const server = await startServer((req, res) => {
    req.resume();
    req.on('end', () => {
      seen.method = req.method;
      seen.url = req.url;
      seen.authorization = req.headers.authorization;
      res.writeHead(204);
      res.end();
    });
  });
  try {
    const outcome = await stopSession(configFor(server.port), 'env-a', 'claude-2');

    assert.strictEqual(outcome.outcome, 'ok');
    assert.strictEqual(seen.method, 'DELETE');
    assert.strictEqual(seen.url, '/environments/env-a/sessions/claude-2');
    assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
  } finally {
    await server.close();
  }
});

// Everything that is not a 2xx decodes as any other route's answer does, so a caller reads the
// stop's refusal off the same slug it reads every other one off — the `409 conflict` the env gate
// answers for a non-running env included, which is the whole worker-proxied family's refusal.
test('a refused session stop carries the controller problem document', async () => {
  const seen: SeenRequest = {};
  const problem: Problem = {
    type: 'conflict',
    title: 'Environment is not running',
    status: 409,
  };
  const server = await scriptedServer(409, problem, seen);
  try {
    const outcome = await stopSession(configFor(server.port), 'env-a', 'claude-2');

    assert.strictEqual(outcome.outcome, 'problem');
    assert.strictEqual(outcome.outcome === 'problem' && outcome.type, 'conflict');
  } finally {
    await server.close();
  }
});

// Run now is a POST with no body, answered `202` with the timer, its `running` set. A timer id is
// opaque, so it crosses the path percent-encoded.
test('run now posts the timer run route and hands back the timer', async () => {
  const seen: SeenRequest = {};
  const answer = { timerId: 't/1 x', title: 'Nightly triage', running: { startedAt: 'now' } };
  const server = await scriptedServer(202, answer, seen);
  try {
    const outcome = await runTimer(configFor(server.port), 't/1 x');

    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, answer);
    assert.strictEqual(seen.method, 'POST');
    assert.strictEqual(seen.url, '/timers/t%2F1%20x/run');
    assert.strictEqual(seen.payload, undefined);
    assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
  } finally {
    await server.close();
  }
});

// The run in flight is the controller's `409 conflict`, read off its slug like any refusal.
test('a refused run now carries the controller problem document', async () => {
  const seen: SeenRequest = {};
  const problem: Problem = { type: 'conflict', title: 'The timer is already running', status: 409 };
  const server = await scriptedServer(409, problem, seen);
  try {
    const outcome = await runTimer(configFor(server.port), 't-1');

    assert.strictEqual(outcome.outcome, 'problem');
    assert.strictEqual(outcome.outcome === 'problem' && outcome.type, 'conflict');
  } finally {
    await server.close();
  }
});

// A timer's delete is a `204` with no body, which a body-decoding route would read as undecodable.
test('a timer delete is a DELETE whose empty 204 is the answer', async () => {
  const seen: SeenRequest = {};
  const server = await startServer((req, res) => {
    req.resume();
    req.on('end', () => {
      seen.method = req.method;
      seen.url = req.url;
      seen.authorization = req.headers.authorization;
      res.writeHead(204);
      res.end();
    });
  });
  try {
    const outcome = await deleteTimer(configFor(server.port), 't-1');

    assert.strictEqual(outcome.outcome, 'ok');
    assert.strictEqual(seen.method, 'DELETE');
    assert.strictEqual(seen.url, '/timers/t-1');
    assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
  } finally {
    await server.close();
  }
});

test('a refused timer delete carries the controller problem document', async () => {
  const seen: SeenRequest = {};
  const problem: Problem = { type: 'not-found', title: 'Timer not found', status: 404 };
  const server = await scriptedServer(404, problem, seen);
  try {
    const outcome = await deleteTimer(configFor(server.port), 't-1');

    assert.strictEqual(outcome.outcome, 'problem');
    assert.strictEqual(outcome.outcome === 'problem' && outcome.type, 'not-found');
  } finally {
    await server.close();
  }
});

// The controller's own MRU, seeding the create picker before anything is typed.
test('the recents read is a GET on the controller MRU', async () => {
  const seen: SeenRequest = {};
  const recents = { items: [{ repo: 'KubeCoderApp/KubeCoder', namespace: 'KubeCoderApp', name: 'KubeCoder' }] };
  const server = await scriptedServer(200, recents, seen);
  try {
    const outcome = await listRecentRepos(configFor(server.port));

    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, recents);
    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/repos/recent');
    assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
  } finally {
    await server.close();
  }
});

// The search query is the operator's raw text — the one value this client puts on the wire that
// is not a contract-shaped id — so it is percent-encoded rather than concatenated. A `+` reaching
// the controller unencoded would decode as a space and search for something else; a `&` would
// start a second parameter.
test('the repo search encodes the typed text into the query string', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(200, { items: [] }, seen);
  try {
    await searchRepos(configFor(server.port), 'design a+b&c');

    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/repos?q=design%20a%2Bb%26c');
  } finally {
    await server.close();
  }
});

// The GitHub reference is the ONLY input (D027, D038): the profile, branch, services, ports and
// memory all come off the repo's own manifest during bring-up and are never sent here. The `202`
// carries a provisioning env — nothing is built yet.
test('a create posts the reference and nothing else', async () => {
  const seen: SeenRequest = {};
  const created: Pick<Environment, 'envId' | 'status'> = {
    envId: 'kubecoder-4f2a1b',
    status: 'provisioning',
  };
  const server = await scriptedServer(202, created, seen);
  try {
    const outcome = await createEnvironment(configFor(server.port), 'KubeCoderApp/KubeCoder');

    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, created);
    assert.strictEqual(seen.method, 'POST');
    assert.strictEqual(seen.url, '/environments');
    assert.strictEqual(seen.contentType, 'application/json');
    assert.deepStrictEqual(JSON.parse(seen.payload || ''), { repo: 'KubeCoderApp/KubeCoder' });
  } finally {
    await server.close();
  }
});

// Every synchronous refusal a create can take — the reference's shape, the namespace whitelist,
// the admission gate (D023, D140) — is a problem document, and it reaches the caller whole:
// the extension pre-empts none of those rules and reports what the controller answered.
test('a create the admission gate blocks is a problem carrying its own document', async () => {
  const seen: SeenRequest = {};
  const problem: Problem = {
    type: 'admission-blocked',
    title: 'Admission blocked',
    status: 409,
    detail: 'srvk8s4 has reached its configured maxEnvironments',
  };
  const server = await scriptedServer(409, problem, seen);
  try {
    const outcome = await createEnvironment(configFor(server.port), 'KubeCoderApp/KubeCoder');

    assert.strictEqual(outcome.outcome, 'problem');
    assert.strictEqual(outcome.outcome === 'problem' && outcome.type, 'admission-blocked');
    assert.deepStrictEqual(outcome.outcome === 'problem' && outcome.problem, problem);
    assert.strictEqual(
      failureCause(outcome),
      'Admission blocked — srvk8s4 has reached its configured maxEnvironments'
    );
  } finally {
    await server.close();
  }
});

test('the capacity read is a GET carrying the credential as a bearer', async () => {
  const seen: SeenRequest = {};
  const capacity = {
    node: 'srvk8s4',
    allocatableMemory: '60Gi',
    committedMemory: '9Gi',
    runningEnvironments: 1,
    overflowEnvironments: 0,
    overflowSlots: 0,
    exemptEnvironments: 0,
  };
  const server = await scriptedServer(200, capacity, seen);
  try {
    const outcome = await readCapacity(configFor(server.port));

    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, capacity);
    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/capacity');
    assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
  } finally {
    await server.close();
  }
});

// The normalization is asserted on the wire, not on the config alone: an origin the operator left
// a trailing slash on must still reach the controller as `/environments`.
test('a trailing slash on the setting does not reach the wire', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(200, FLEET, seen);
  try {
    const read = readControllerConfig('http://127.0.0.1:' + server.port + '/', CREDENTIAL);
    assert.strictEqual(read.outcome, 'ok');
    if (read.outcome !== 'ok') {
      return;
    }
    await listEnvironments(read.config);

    assert.strictEqual(seen.url, '/environments');
  } finally {
    await server.close();
  }
});

// The 401 arm is taken before the body is looked at, so a refusal is the same state whether the
// controller answered with its problem document or something in front of it answered with HTML.
test('a 401 is a refused credential whatever body carries it', async () => {
  for (const body of [
    { type: 'unauthenticated', title: 'Unauthenticated', status: 401 },
    '<html><body>401 Authorization Required</body></html>',
  ]) {
    const seen: SeenRequest = {};
    const server = await scriptedServer(401, body, seen);
    try {
      const outcome = await listEnvironments(configFor(server.port));
      assert.deepStrictEqual(outcome, { outcome: 'unauthenticated' });
    } finally {
      await server.close();
    }
  }
});

// Every other controller answer hands back the slug the caller branches on, plus the whole
// document with its extension members.
test('a problem+json answer keeps its slug and its document', async () => {
  const problem: Problem = {
    type: 'conflict',
    title: 'Conflict',
    status: 409,
    detail: 'the environment is not running',
  };
  const seen: SeenRequest = {};
  const server = await scriptedServer(409, problem, seen);
  try {
    const outcome = await listEnvironments(configFor(server.port));

    assert.strictEqual(outcome.outcome, 'problem');
    if (outcome.outcome !== 'problem') {
      return;
    }
    assert.strictEqual(outcome.status, 409);
    assert.strictEqual(outcome.type, 'conflict');
    assert.deepStrictEqual(outcome.problem, problem);
  } finally {
    await server.close();
  }
});

// A non-2xx a caller could not discriminate on is a failure, not a problem: there is no slug to
// branch on.
test('a non-2xx with no problem type is a named failure', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(502, '<html>bad gateway</html>', seen);
  try {
    const outcome = await listEnvironments(configFor(server.port));
    assert.deepStrictEqual(outcome, {
      outcome: 'failed',
      reason: 'HTTP 502 with an undecodable body',
    });
  } finally {
    await server.close();
  }
});

// The parse boundary: the declared wire type is reached only past a shape check, so a 2xx that is
// not a JSON object never stands in for one.
test('a 2xx that is not a JSON object is a named failure', async () => {
  for (const [body, reason] of [
    ['not json at all', 'HTTP 200 with an undecodable body'],
    ['[]', 'HTTP 200 with a non-object body'],
  ]) {
    const seen: SeenRequest = {};
    const server = await scriptedServer(200, body, seen);
    try {
      const outcome = await listEnvironments(configFor(server.port));
      assert.deepStrictEqual(outcome, { outcome: 'failed', reason });
    } finally {
      await server.close();
    }
  }
});

// The transport half of the never-throws contract, and the sentinel sweep over it: a failure the
// operator is shown names its cause and carries no part of the credential.
test('an unreachable controller fails by name and does not echo the credential', async () => {
  const server = await startServer(() => {
    /* never asked for anything */
  });
  const port = server.port;
  await server.close();

  const outcome = await listEnvironments(configFor(port));

  assert.strictEqual(outcome.outcome, 'failed');
  const reason = outcome.outcome === 'failed' ? outcome.reason : '';
  assert.ok(reason.includes('ECONNREFUSED'), reason);
  assert.ok(!JSON.stringify(outcome).includes(CREDENTIAL), 'the credential was echoed');
});

// A base URL the URL parser refuses makes `openRequest` throw synchronously; catching it is what
// makes the never-rejects contract hold, because past that point nothing binds a `reject`.
test('an unusable base URL resolves rather than throwing', async () => {
  const outcome = await listEnvironments({ baseUrl: 'kubecoder.home', credential: CREDENTIAL });

  assert.strictEqual(outcome.outcome, 'failed');
  assert.ok(!JSON.stringify(outcome).includes(CREDENTIAL), 'the credential was echoed');
});

// A controller that accepts the connection and never answers is the case a timeout exists for:
// the call settles on its own clock, naming the bound it gave up at.
test('a silent controller settles on the call timeout', async () => {
  const server = await startServer(() => {
    /* accepts the request and answers nothing */
  });
  try {
    const outcome = await listEnvironments(configFor(server.port), { timeoutMs: 50 });
    assert.deepStrictEqual(outcome, { outcome: 'failed', reason: 'timeout after 50ms' });
  } finally {
    await server.close();
  }
});

// What the one surface that reports a failure to the operator says. The problem arm prefers the
// authored title, falls back to the slug when the document carries none, and appends the detail.
test('the reported cause names each refusal', () => {
  assert.strictEqual(
    failureCause({ outcome: 'unauthenticated' }),
    'the controller refused this credential'
  );
  assert.strictEqual(
    failureCause({ outcome: 'failed', reason: 'timeout after 50ms' }),
    'timeout after 50ms'
  );
  assert.strictEqual(
    failureCause({
      outcome: 'problem',
      status: 409,
      type: 'conflict',
      problem: { type: 'conflict', title: 'Conflict', status: 409, detail: 'not running' },
    }),
    'Conflict — not running'
  );
  assert.strictEqual(
    failureCause({
      outcome: 'problem',
      status: 500,
      type: 'internal-error',
      problem: { type: 'internal-error', title: '', status: 500 },
    }),
    'internal-error'
  );
});

// The envelope is the generated one: `items` is optional on the wire, so a caller reads it as
// such rather than trusting the declaration. This pins that the client hands the envelope back
// whole, empty key and all.
test('an envelope with no items rides through as it arrived', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(200, {}, seen);
  try {
    const outcome: ControllerOutcome<EnvironmentListResponse> = await listEnvironments(
      configFor(server.port)
    );
    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, {});
  } finally {
    await server.close();
  }
});

// The controller's end of an open stream: what it recorded off the dial, and the two things it
// can do once the connection is up.
interface StreamServer extends StartedServer {
  push(event: string, data: string): void;
  end(): void;
}

// A server that answers `GET /stream` the way the controller does — 200 and the headers flushed
// before any frame — and then holds the connection.
async function streamServer(seen: SeenRequest): Promise<StreamServer> {
  let held: ServerResponse | null = null;
  const started = await startServer((req, res) => {
    req.resume();
    req.on('end', () => {
      seen.method = req.method;
      seen.url = req.url;
      seen.authorization = req.headers.authorization;
      seen.accept = req.headers.accept;
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.write(': keepalive\n\n');
      held = res;
    });
  });
  return {
    port: started.port,
    close: started.close,
    push(event: string, data: string): void {
      if (held) {
        held.write('event: ' + event + '\ndata: ' + data + '\n\n');
      }
    },
    end(): void {
      if (held) {
        held.end();
      }
    },
  };
}

// Polls until `predicate` holds. Frames cross a socket, so nothing here can await them directly.
function waitFor(predicate: () => boolean, description: string): Promise<void> {
  const deadline = Date.now() + 2000;
  return new Promise((resolve, reject) => {
    function poll(): void {
      if (predicate()) {
        resolve();
        return;
      }
      if (Date.now() > deadline) {
        reject(new Error('timed out waiting for ' + description));
        return;
      }
      setTimeout(poll, 5);
    }
    poll();
  });
}

// The dial is an ordinary authenticated GET that asks for the SSE media type, and its outcome is
// decided on the headers alone — the frames come after.
test('the stream dial carries the credential and asks for events', async () => {
  const seen: SeenRequest = {};
  const server = await streamServer(seen);
  const frames: SseFrame[] = [];
  try {
    const outcome = await connectFleetStream(configFor(server.port), (frame) => frames.push(frame));
    assert.strictEqual(outcome.outcome, 'ok');

    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/stream');
    assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
    assert.strictEqual(seen.accept, 'text/event-stream');

    server.push('state', '{"envId":"env-a"}');
    await waitFor(() => frames.length === 1, 'the frame to arrive');
    assert.deepStrictEqual(frames[0], { event: 'state', data: '{"envId":"env-a"}' });

    if (outcome.outcome === 'ok') {
      outcome.body.close();
      await outcome.body.closed;
    }
  } finally {
    await server.close();
  }
});

// The controller closing the stream — a restart, an ingress timeout — resolves the connection's
// `closed`, which is the caller's signal to reconnect.
test('a stream the controller ends resolves closed', async () => {
  const seen: SeenRequest = {};
  const server = await streamServer(seen);
  try {
    const outcome = await connectFleetStream(configFor(server.port), () => undefined);
    assert.strictEqual(outcome.outcome, 'ok');

    server.end();
    if (outcome.outcome === 'ok') {
      await outcome.body.closed;
    }
  } finally {
    await server.close();
  }
});

// The dial lands on the same arms every other call does, so a 401 on it reaches the credential
// state through the one place that reads it.
test('a 401 on the dial is a refused credential', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(401, '<html>not a problem document</html>', seen);
  try {
    const outcome = await connectFleetStream(configFor(server.port), () => undefined);
    assert.deepStrictEqual(outcome, { outcome: 'unauthenticated' });
  } finally {
    await server.close();
  }
});

test('a problem answer on the dial keeps its slug and its document', async () => {
  const seen: SeenRequest = {};
  const problem: Problem = {
    type: 'forbidden',
    title: 'Forbidden',
    status: 403,
    detail: 'an env-scoped principal has no business reading the whole fleet',
  };
  const server = await scriptedServer(403, problem, seen);
  try {
    const outcome = await connectFleetStream(configFor(server.port), () => undefined);
    assert.strictEqual(outcome.outcome, 'problem');
    if (outcome.outcome === 'problem') {
      assert.strictEqual(outcome.type, 'forbidden');
      assert.deepStrictEqual(outcome.problem, problem);
    }
  } finally {
    await server.close();
  }
});

// Only a 200 is a stream: anything else in the 2xx range answered a different question, and the
// caller must not be handed a connection that will never carry a frame.
test('a 2xx that is not 200 is a named failure', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(202, {}, seen);
  try {
    const outcome = await connectFleetStream(configFor(server.port), () => undefined);
    assert.deepStrictEqual(outcome, { outcome: 'failed', reason: 'HTTP 202 is not a stream' });
  } finally {
    await server.close();
  }
});

// A controller that cannot be dialled at all resolves like every other failure — never a throw,
// and never with the credential in the reason.
test('an unreachable controller fails the dial by name', async () => {
  // Port 1 is reserved and nothing listens on it: the connection is refused, not timed out.
  const outcome = await connectFleetStream(
    { baseUrl: 'http://127.0.0.1:1', credential: CREDENTIAL },
    () => undefined
  );
  assert.strictEqual(outcome.outcome, 'failed');
  if (outcome.outcome === 'failed') {
    assert.ok(outcome.reason.includes('ECONNREFUSED'), outcome.reason);
    assert.ok(!outcome.reason.includes(CREDENTIAL), 'the credential was echoed');
  }
});

test('an unusable base URL resolves rather than throwing on the dial', async () => {
  const outcome = await connectFleetStream(
    { baseUrl: 'not-a-url', credential: CREDENTIAL },
    () => undefined
  );
  assert.strictEqual(outcome.outcome, 'failed');
});

// --- the two open redirects (R40) ------------------------------------------------------------

const SSH_DEEP_LINK =
  'vscode://vscode-remote/ssh-remote+ubuntu@env-a.home/work/proj?windowId=_blank';
const TUNNEL_DEEP_LINK =
  'vscode://vscode-remote/tunnel+kubecoder-a1b2c3/work/proj?windowId=_blank';

// The redirect is READ, not followed: Node follows none on its own, so the `Location` header is
// the whole answer and the deep link crosses back verbatim.
test('the ssh open route hands back the location it redirects to', async () => {
  const seen: SeenRequest = {};
  const server = await redirectServer(307, { location: SSH_DEEP_LINK }, seen);
  try {
    const outcome = await readSshOpenLink(configFor(server.port), 'env-a');

    assert.deepStrictEqual(outcome, { outcome: 'ok', body: SSH_DEEP_LINK });
    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/environments/env-a/ssh/open');
  } finally {
    await server.close();
  }
});

test('the tunnel open route hands back the location it redirects to', async () => {
  const seen: SeenRequest = {};
  const server = await redirectServer(307, { location: TUNNEL_DEEP_LINK }, seen);
  try {
    const outcome = await readTunnelOpenLink(configFor(server.port), 'env-a');

    assert.deepStrictEqual(outcome, { outcome: 'ok', body: TUNNEL_DEEP_LINK });
    assert.strictEqual(seen.url, '/environments/env-a/tunnel/open');
  } finally {
    await server.close();
  }
});

// Both routes answer a BARE 404 for a transport that is not up — deliberately indistinguishable
// from an unknown environment — so the cause names both readings rather than picking one, and the
// empty body does not read as an undecodable one.
test('a transport that is not up is a named cause, not a decode failure', async () => {
  const seen: SeenRequest = {};
  const server = await redirectServer(404, {}, seen);
  try {
    for (const read of [readSshOpenLink, readTunnelOpenLink]) {
      const outcome = await read(configFor(server.port), 'env-a');
      assert.strictEqual(outcome.outcome, 'failed');
      if (outcome.outcome === 'failed') {
        assert.match(outcome.reason, /the transport is not up, or the environment is gone/);
      }
    }
  } finally {
    await server.close();
  }
});

// A redirect with no `Location` is a refusal, not an open of nothing.
test('a redirect carrying no location is a failure', async () => {
  const seen: SeenRequest = {};
  const server = await redirectServer(307, {}, seen);
  try {
    const outcome = await readSshOpenLink(configFor(server.port), 'env-a');
    assert.deepStrictEqual(outcome, {
      outcome: 'failed',
      reason: 'the controller redirected to nowhere',
    });
  } finally {
    await server.close();
  }
});

// The route is unauthenticated at the controller, but a 401 raised by anything in front of it is
// the same refusal every other call reports — which is what puts the panel into its first-run
// state through the one seam.
test('a 401 on an open route is the credential refusal', async () => {
  const seen: SeenRequest = {};
  const server = await redirectServer(401, {}, seen);
  try {
    const outcome = await readSshOpenLink(configFor(server.port), 'env-a');
    assert.deepStrictEqual(outcome, { outcome: 'unauthenticated' });
  } finally {
    await server.close();
  }
});

// A 200 is not the deep link the caller asked for, and must not be handed back as one.
test('a 2xx on an open route carries no deep link', async () => {
  const seen: SeenRequest = {};
  const server = await scriptedServer(200, { url: SSH_DEEP_LINK }, seen);
  try {
    const outcome = await readSshOpenLink(configFor(server.port), 'env-a');
    assert.deepStrictEqual(outcome, {
      outcome: 'failed',
      reason: 'HTTP 200 carries no deep link',
    });
  } finally {
    await server.close();
  }
});

// The two enrollment routes (R35) are the only calls this client makes with no bearer: they are
// what a machine holding NO credential reaches, and the controller declares both open. A bearer
// header here would be one this machine cannot have.
test('the enrollment request is a POST naming the machine, with no bearer', async () => {
  const seen: SeenRequest = {};
  const ticket = { requestId: 'Zm9vYmFyYmF6cXV4MTIzNDU2', verificationCode: '418306', name: 'macbook' };
  const server = await scriptedServer(200, ticket, seen);
  try {
    const outcome = await enrollClient('http://127.0.0.1:' + server.port, 'MacBook');

    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, ticket);
    assert.strictEqual(seen.method, 'POST');
    assert.strictEqual(seen.url, '/clients/enrollments');
    assert.strictEqual(seen.payload, JSON.stringify({ name: 'MacBook' }));
    assert.strictEqual(seen.authorization, undefined);
  } finally {
    await server.close();
  }
});

// The request id is the one secret guarding the handoff and it comes off the wire, so it is
// percent-encoded into the path rather than concatenated the way a contract-shaped id is.
test('the enrollment poll is a GET by request id, encoded and unauthenticated', async () => {
  const seen: SeenRequest = {};
  const status = { state: 'approved', name: 'macbook', credential: CREDENTIAL };
  const server = await scriptedServer(200, status, seen);
  try {
    const outcome = await readEnrollment('http://127.0.0.1:' + server.port, 'a b/c');

    assert.strictEqual(outcome.outcome, 'ok');
    assert.deepStrictEqual(outcome.outcome === 'ok' && outcome.body, status);
    assert.strictEqual(seen.method, 'GET');
    assert.strictEqual(seen.url, '/clients/enrollments/a%20b%2Fc');
    assert.strictEqual(seen.authorization, undefined);
    // A request-less GET writes no body, so it declares no content type.
    assert.strictEqual(seen.contentType, undefined);
  } finally {
    await server.close();
  }
});

// A name the controller refuses (422), a name a static client holds and a parked set that is full
// (both 409) reach the caller as problems carrying their slug, like every other refusal.
test('a refused enrollment keeps its slug and its document', async () => {
  const seen: SeenRequest = {};
  const problem = { type: 'conflict', title: 'Too many pending enrollment requests', status: 409 };
  const server = await scriptedServer(409, problem, seen);
  try {
    const outcome = await enrollClient('http://127.0.0.1:' + server.port, 'macbook');

    assert.deepStrictEqual(outcome, { outcome: 'problem', status: 409, type: 'conflict', problem });
  } finally {
    await server.close();
  }
});

// The origin alone is the whole of what the enrollment routes need — the credential half of
// readControllerConfig is the very absence the flow exists to end — and it is normalised the same
// way, since it is the same operator-typed setting.
test('the origin alone reads without a credential, normalised the same way', () => {
  assert.deepStrictEqual(readControllerOrigin('  https://kubecoder.home/  '), {
    outcome: 'ok',
    baseUrl: 'https://kubecoder.home',
  });
  assert.deepStrictEqual(readControllerOrigin('   '), {
    outcome: 'unconfigured',
    reason: 'no controller URL is configured',
  });
  assert.deepStrictEqual(readControllerOrigin(undefined), {
    outcome: 'unconfigured',
    reason: 'no controller URL is configured',
  });
});

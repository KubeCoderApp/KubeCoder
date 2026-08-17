'use strict';

// The permanent wiring harness over extension.js (slice 131, R4). It stands up real
// localhost servers for both surfaces the extension dials, loads a FRESH copy of
// extension.js against the fake host (test/support/fake-vscode.js), and drives the
// real activate().
//
// Two things it deliberately does not do:
//
//   - **It does not stub `lib/`.** The HTTP-backed reads run their real
//     implementations against real servers, which is what makes this a wiring harness
//     rather than a second unit suite. The one value rewritten on the way through is
//     the worker's PORT: 44556 is fixed in production and is held by the live worker
//     inside a dev pod, so no test can bind it. The options extension.js passed are
//     recorded first and asserted by the suite, so the production host, port, path and
//     timeout are pinned rather than bypassed.
//   - **It does not reach host behaviour.** See fake-vscode.js.
//
// extension.js holds module-level state (the window id, the in-flight guards, the
// warning item), so every harness loads its own copy of the module and drops it again
// on close.

const http = require('node:http');
const Module = require('node:module');
const { createFakeVscode, createContext } = require('./fake-vscode');

const EXTENSION_PATH = require.resolve('../../extension.js');
const realSessions = require('../../lib/sessions');
const realEvents = require('../../lib/events');
const realViewers = require('../../lib/viewers');

// The controller values a pod is handed. The token is a sentinel: the suite asserts no
// report ever carries it.
const ENV_ID = 'kubecodertestrepo-a1b2c3';
const TOKEN = 'fixture-self-action-token';

// Start an http server on an ephemeral port (listen(0)), the fixture pattern the rest
// of the suite uses. closeAllConnections() is what the SSE stream adds: an idle
// keep-alive or an open event-stream socket would otherwise hold close() indefinitely.
function startServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        port,
        close: () =>
          new Promise((done) => {
            server.closeAllConnections();
            server.close(() => done());
          }),
      });
    });
  });
}

// Wait until predicate() holds or the deadline elapses; rejects on timeout so a missed
// event fails loudly rather than as a silent negative assertion.
function waitFor(predicate, timeoutMs) {
  const deadline = Date.now() + (timeoutMs || 2000);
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

// Consume one scripted response. The last entry repeats, so a test scripts only the
// answers it cares about telling apart.
function nextScripted(queue, fallback) {
  if (queue.length === 0) {
    return fallback;
  }
  return queue.length === 1 ? queue[0] : queue.shift();
}

// Answer one scripted response, optionally holding it open for delayMs. A held
// response is the only way a test can be inside a call the extension serializes on:
// the request has landed, the flow has not returned, and a second entry point can be
// driven against the guard.
function respond(res, scripted, delayMs) {
  const send = () => {
    const ok = scripted.status >= 200 && scripted.status < 300;
    res.writeHead(scripted.status, {
      'content-type': ok ? 'application/json' : 'application/problem+json',
    });
    res.end(typeof scripted.body === 'string' ? scripted.body : JSON.stringify(scripted.body));
  };
  if (delayMs) {
    setTimeout(send, delayMs);
  } else {
    send();
  }
}

// The worker's unauthenticated localhost surface: the one-shot session list, the
// open-session SSE channel and the setup-progress SSE channel. Event-stream responses
// are kept so a test can push frames down them.
//
// The setup-progress channel is a LEVEL, so the fixture answers every connection with
// the current phase as its first frame, exactly as the worker does — a test that opts
// into `setupPhase: 'finished'` is the pod whose setup ended before this window ever
// activated.
function startWorkerServer(state) {
  return startServer((req, res) => {
    if (req.url === '/local/setup/events') {
      state.setupRequests.push(req.url);
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.flushHeaders();
      state.setupStreams.push(res);
      res.write('data: ' + JSON.stringify({ phase: state.setupPhase }) + '\n\n');
      return;
    }
    if (req.method === 'POST' && req.url === '/local/viewers') {
      let raw = '';
      req.setEncoding('utf8');
      req.on('data', (chunk) => {
        raw += chunk;
      });
      req.on('end', () => {
        state.viewerReports.push(JSON.parse(raw));
        res.writeHead(204);
        res.end();
      });
      return;
    }
    if (req.url.startsWith('/local/sessions/events')) {
      state.eventRequests.push(req.url);
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.flushHeaders();
      state.streams.push(res);
      return;
    }
    if (req.url === '/local/sessions') {
      state.sessionReads += 1;
      respond(res, state.sessions, state.sessionDelayMs);
      return;
    }
    res.writeHead(404);
    res.end();
  });
}

// The controller's surface ①: this env's snapshot and its two lifecycle routes. Both
// are request-less POSTs, so what is recorded is the raw body — '' is the assertion
// that no request model crept back onto either verb.
function startControllerServer(state) {
  return startServer((req, res) => {
    let raw = '';
    req.setEncoding('utf8');
    req.on('data', (chunk) => {
      raw += chunk;
    });
    req.on('end', () => {
      state.authorizations.push(req.headers.authorization);
      if (req.method === 'POST' && req.url.endsWith('/restart')) {
        state.restartRequests.push({ url: req.url, body: raw });
        respond(
          res,
          nextScripted(state.restartResponses, { status: 202, body: environmentBody([]) }),
          state.restartDelayMs
        );
        return;
      }
      if (req.method === 'POST' && req.url.endsWith('/stop')) {
        state.stopRequests.push({ url: req.url, body: raw });
        respond(res, nextScripted(state.stopResponses, { status: 202, body: environmentBody([]) }));
        return;
      }
      state.environmentReads += 1;
      // A scripted read may carry its own `delayMs`, which is how a test puts two reads
      // in flight at once and decides which of them answers first.
      const scripted = nextScripted(state.environmentResponses, {
        status: 200,
        body: { envId: ENV_ID, name: 'Test Repo', status: 'running', issues: [] },
      });
      respond(res, scripted, scripted.delayMs);
    });
  });
}

// Load a fresh extension.js with `vscode` and the three port-bound loopback clients
// supplied by the harness. The interception is scoped to extension.js's own requires: a
// `lib/` module requiring one of these names gets the real one.
function loadExtension(overrides) {
  delete require.cache[EXTENSION_PATH];
  const load = Module._load;
  Module._load = function (request, parent) {
    if (parent && parent.filename === EXTENSION_PATH && Object.hasOwn(overrides, request)) {
      return overrides[request];
    }
    return load.apply(this, arguments);
  };
  try {
    return require(EXTENSION_PATH);
  } finally {
    Module._load = load;
  }
}

async function startHarness(options) {
  const opts = options || {};

  const worker = {
    // The no-sessions default is the body the loopback surface actually sends: a
    // bare `{}`, since `omitempty` drops the empty slice.
    sessions: opts.sessions || { status: 200, body: {} },
    sessionDelayMs: opts.sessionDelayMs || 0,
    sessionReads: 0,
    eventRequests: [],
    streams: [],
    viewerReports: [],
    setupPhase: opts.setupPhase || 'running',
    setupRequests: [],
    setupStreams: [],
  };
  const controller = {
    environmentResponses: (opts.environmentResponses || []).slice(),
    restartResponses: (opts.restartResponses || []).slice(),
    stopResponses: (opts.stopResponses || []).slice(),
    restartDelayMs: opts.restartDelayMs || 0,
    environmentReads: 0,
    restartRequests: [],
    stopRequests: [],
    authorizations: [],
  };

  const workerServer = await startWorkerServer(worker);
  const controllerServer = await startControllerServer(controller);

  const { vscode, host } = createFakeVscode();
  const context = createContext(opts);
  host.workspaceFolders = opts.workspaceFolders;

  const sessionOptions = [];
  const consumerOptions = [];
  const setupConsumerOptions = [];
  const viewerOptions = [];

  // The servers are already listening, and a listening server holds the event loop
  // open while `node --test` applies no default timeout: an extension.js that throws
  // at load would hang the whole run instead of reddening it — which is the regression
  // this harness exists to catch.
  let extension;
  try {
    extension = loadExtension({
      vscode,
      './lib/sessions': {
        fetchSessions(callOptions) {
          sessionOptions.push(callOptions);
          return realSessions.fetchSessions({ ...callOptions, port: workerServer.port });
        },
      },
      './lib/events': {
        startOpenSessionConsumer(callOptions) {
          consumerOptions.push(callOptions);
          return realEvents.startOpenSessionConsumer({
            ...callOptions,
            port: workerServer.port,
          });
        },
        startSetupProgressConsumer(callOptions) {
          setupConsumerOptions.push(callOptions);
          return realEvents.startSetupProgressConsumer({
            ...callOptions,
            port: workerServer.port,
          });
        },
      },
      './lib/viewers': {
        startViewerReporter(callOptions) {
          viewerOptions.push(callOptions);
          return realViewers.startViewerReporter({
            ...callOptions,
            port: workerServer.port,
          });
        },
      },
    });
  } catch (err) {
    await workerServer.close();
    await controllerServer.close();
    throw err;
  }

  const envPatch = Object.assign(
    {
      KUBECODER_ENVIRONMENT_ID: ENV_ID,
      KUBECODER_CONTROLLER_URL: 'http://127.0.0.1:' + controllerServer.port,
      KUBECODER_ENV_TOKEN: TOKEN,
      // The pod's own manifest must never be read by a test: every project-command
      // case points this at a path of its own.
      KUBECODER_ENV_JSON: '/nonexistent/kubecoder-harness/env.json',
    },
    opts.env
  );
  const savedEnv = new Map();
  for (const [name, value] of Object.entries(envPatch)) {
    savedEnv.set(name, process.env[name]);
    if (value === undefined) {
      delete process.env[name];
    } else {
      process.env[name] = value;
    }
  }

  // The quiet-failure layers report their causes through console.warn; capturing keeps
  // the suite's output clean and makes "did it name the cause" assertable.
  const warnings = [];
  const realWarn = console.warn;
  console.warn = (message) => {
    warnings.push(String(message));
  };

  let torndown = false;

  const harness = {
    host,
    worker,
    controller,
    warnings,
    sessionOptions,
    consumerOptions,
    setupConsumerOptions,
    viewerOptions,

    activate() {
      return extension.activate(context);
    },

    // Everything this activation injected into the WINDOW-WIDE environment
    // collection, which VS Code replays into every terminal in the window. What is
    // absent from it is as load-bearing as what is in it.
    get windowEnvironment() {
      return context.environmentVariableCollection.replaced;
    },

    // The window id this activation minted and injected, or '' when the injection
    // failed. Read off the collection rather than the log line.
    get windowId() {
      const injected = harness.windowEnvironment.find(
        (entry) => entry.name === 'KUBECODER_VSCODE_WINDOW_ID'
      );
      return injected ? injected.value : '';
    },

    // Both detached activation chains have had their turn: the sessions read is the
    // one every activation makes, and a short tick past it covers the warning
    // surface's read landing on the same loopback.
    async settle() {
      await waitFor(() => worker.sessionReads >= 1);
      await sleep(25);
    },

    pushSignal(signal) {
      for (const stream of worker.streams) {
        stream.write('data: ' + JSON.stringify(signal) + '\n\n');
      }
    },

    // The setup-progress transition: the level leaves `running` while this window is
    // connected, which is the reported case — the window activated first and the setup
    // step failed minutes later.
    pushSetupPhase(phase) {
      worker.setupPhase = phase;
      for (const stream of worker.setupStreams) {
        stream.write('data: ' + JSON.stringify({ phase }) + '\n\n');
      }
    },

    endStreams() {
      for (const stream of worker.streams.splice(0)) {
        stream.end();
      }
    },

    endSetupStreams() {
      for (const stream of worker.setupStreams.splice(0)) {
        stream.end();
      }
    },

    // Tear the extension down the way the host does on shutdown.
    disposeExtension() {
      if (torndown) {
        return;
      }
      torndown = true;
      for (const subscription of context.subscriptions.slice().reverse()) {
        subscription.dispose();
      }
      extension.deactivate();
    },

    async close() {
      try {
        harness.disposeExtension();
      } finally {
        console.warn = realWarn;
        for (const [name, value] of savedEnv) {
          if (value === undefined) {
            delete process.env[name];
          } else {
            process.env[name] = value;
          }
        }
        for (const stream of worker.streams.splice(0).concat(worker.setupStreams.splice(0))) {
          stream.destroy();
        }
        await workerServer.close();
        await controllerServer.close();
        delete require.cache[EXTENSION_PATH];
      }
    },
  };

  return harness;
}

// Run body() against a harness and close it whatever happens.
async function withHarness(options, body) {
  const harness = await startHarness(options);
  try {
    await body(harness);
  } finally {
    await harness.close();
  }
}

// An Environment snapshot as the controller sends it — only the fields the extension
// reads; the client returns the body verbatim. `mode` is required on the wire, and a
// recovery env is this call with its second argument.
function environmentBody(issues, mode = 'normal') {
  return { envId: ENV_ID, name: 'Test Repo', status: 'running', mode, issues };
}

module.exports = { withHarness, environmentBody, waitFor, sleep, TOKEN };

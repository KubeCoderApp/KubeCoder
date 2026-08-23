'use strict';

// The permanent wiring harness over extension.js (slice 131, R4). It stands up real
// localhost servers for both surfaces the extension dials, loads a FRESH copy of
// extension.js against the fake host (test/support/fake-vscode.js), and drives the
// real activate().
//
// Two things it deliberately does not do:
//
//   - **It does not stub `lib/`.** The HTTP-backed reads and the env-name read/watch run
//     their real implementations, against real servers and a real directory, which is
//     what makes this a wiring harness rather than a second unit suite. Two values are
//     rewritten on the way through, both fixed production locations a test cannot use:
//     the worker's PORT (44556 is held by the live worker inside a dev pod, so no test
//     can bind it) and `lib/envname`'s ENV_NAME_DIR (`/run/kubecoder` is the live name
//     file of the pod the suite runs in, which no test may read or write).
//     The options extension.js passed are recorded first and asserted by the suite, so
//     the production host, port, path and timeout are pinned rather than bypassed.
//   - **It does not reach host behaviour.** See fake-vscode.js.
//
// extension.js holds module-level state (the window id, the in-flight guards, the
// warning item), so every harness loads its own copy of the module and drops it again
// on close.

const fs = require('node:fs');
const http = require('node:http');
const Module = require('node:module');
const os = require('node:os');
const path = require('node:path');
const { createFakeVscode, createContext } = require('./fake-vscode');

const EXTENSION_PATH = require.resolve('../../extension.js');
const realSessions = require('../../lib/sessions');
const realEvents = require('../../lib/events');
const realViewers = require('../../lib/viewers');
const realEnvname = require('../../lib/envname');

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

// The worker's unauthenticated localhost surface: the one-shot session list and the
// open-session SSE channel. Event-stream responses are kept so a test can push frames
// down them.
function startWorkerServer(state) {
  return startServer((req, res) => {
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

// Write one pushed-state frame to every live stream and make it the state a LATER
// connection opens on — the controller's snapshot-on-connect, so a reconnect finds the
// truth rather than replaying a log.
function pushState(state, env) {
  state.environment = env;
  for (const stream of state.stateStreams) {
    stream.write('data: ' + JSON.stringify(env) + '\n\n');
  }
}

// The controller's surface ①: the pushed environment state and the two lifecycle
// routes. The lifecycle verbs are request-less POSTs, so what is recorded is the raw
// body — '' is the assertion that no request model crept back onto either verb.
//
// Anything else lands in `otherRequests` and is answered 404: this extension has no
// second state path, so a one-shot read creeping back in is a reddened assertion rather
// than a silently-served request.
function startControllerServer(state) {
  return startServer((req, res) => {
    if (req.method === 'GET' && req.url === '/environments/' + ENV_ID + '/state') {
      state.authorizations.push(req.headers.authorization);
      state.stateRequests.push(req.url);
      if (state.stateStatus !== 200) {
        res.writeHead(state.stateStatus, { 'content-type': 'application/problem+json' });
        res.end(JSON.stringify({ type: 'not-found', title: 'Unknown environment' }));
        return;
      }
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.flushHeaders();
      state.stateStreams.push(res);
      // The snapshot the stream opens with, exactly as the route does.
      res.write('data: ' + JSON.stringify(state.environment) + '\n\n');
      return;
    }
    let raw = '';
    req.setEncoding('utf8');
    req.on('data', (chunk) => {
      raw += chunk;
    });
    req.on('end', () => {
      state.authorizations.push(req.headers.authorization);
      if (req.method === 'POST' && req.url.endsWith('/restart')) {
        state.restartRequests.push({ url: req.url, body: raw });
        // What a restart does to the environment reaches the window the way it does in
        // production — as a pushed frame, not as an answer to this call.
        if (state.pushOnRestart) {
          pushState(state, state.pushOnRestart);
        }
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
      state.otherRequests.push({ method: req.method, url: req.url });
      res.writeHead(404, { 'content-type': 'application/problem+json' });
      res.end(JSON.stringify({ type: 'not-found', title: 'No such route' }));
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
  };
  const controller = {
    // The environment every state stream opens on, and the state `pushEnvState` moves.
    environment: opts.environment || environmentBody([]),
    stateStatus: opts.stateStatus || 200,
    stateRequests: [],
    stateStreams: [],
    pushOnRestart: opts.pushOnRestart || null,
    restartResponses: (opts.restartResponses || []).slice(),
    stopResponses: (opts.stopResponses || []).slice(),
    restartDelayMs: opts.restartDelayMs || 0,
    restartRequests: [],
    stopRequests: [],
    otherRequests: [],
    authorizations: [],
  };

  const workerServer = await startWorkerServer(worker);
  const controllerServer = await startControllerServer(controller);

  // The harness's stand-in for /run/kubecoder: the real read and the real fs watch run
  // against it, so a rename driven through renameEnvironment() exercises the same
  // tmp-then-rename event sequence the worker produces.
  const envNameDir = fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-harness-envname-'));

  const { vscode, host } = createFakeVscode();
  const context = createContext(opts);
  host.workspaceFolders = opts.workspaceFolders;

  const sessionOptions = [];
  const consumerOptions = [];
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
        // Passed through untouched: this stream's endpoint is not an option
        // extension.js hands over but the origin, token and env id it reads from the
        // pod's environment, which the harness sets to the fake controller's — so what
        // it dialled is asserted on the wire rather than off a recorded call.
        startEnvStateConsumer: realEvents.startEnvStateConsumer,
      },
      './lib/envname': { ...realEnvname, ENV_NAME_DIR: envNameDir },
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
    fs.rmSync(envNameDir, { recursive: true, force: true });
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
    viewerOptions,

    activate() {
      return extension.activate(context);
    },

    // A `kc env rename` as the worker performs it: tmp-then-rename with a trailing
    // newline (worker/internal/envname/envname.go:31-36). An empty name is a clear,
    // which removes the file rather than writing a blank one.
    renameEnvironment(name) {
      const target = path.join(envNameDir, realEnvname.ENV_NAME_FILE);
      if (name === '') {
        fs.rmSync(target, { force: true });
        return;
      }
      fs.writeFileSync(target + '.tmp', name + '\n');
      fs.renameSync(target + '.tmp', target);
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
    // one every activation makes, and a short tick past it covers the pushed-state
    // stream's snapshot frame landing.
    async settle() {
      await waitFor(() => worker.sessionReads >= 1);
      await sleep(25);
    },

    // The state stream is connected and its snapshot frame has been applied.
    async settleState() {
      await waitFor(() => controller.stateRequests.length >= 1);
      await sleep(25);
    },

    pushSignal(signal) {
      for (const stream of worker.streams) {
        stream.write('data: ' + JSON.stringify(signal) + '\n\n');
      }
    },

    // The controller detected a change and pushed the whole environment — the reported
    // case, where the window was attached long before the entry landed on the list.
    pushEnvState(env) {
      pushState(controller, env);
    },

    // A raw frame, for the shapes an Environment cannot take.
    pushEnvFrame(payload) {
      for (const stream of controller.stateStreams) {
        stream.write('data: ' + payload + '\n\n');
      }
    },

    endStreams() {
      for (const stream of worker.streams.splice(0)) {
        stream.end();
      }
    },

    endStateStreams() {
      for (const stream of controller.stateStreams.splice(0)) {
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
        for (const stream of worker.streams.splice(0).concat(controller.stateStreams.splice(0))) {
          stream.destroy();
        }
        await workerServer.close();
        await controllerServer.close();
        fs.rmSync(envNameDir, { recursive: true, force: true });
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
// reads; the client returns the body verbatim. `mode` and `setupRunning` are both
// required on the wire, so every fixture carries them: a recovery env is this call with
// its second argument, an env mid-setup with its third.
function environmentBody(issues, mode = 'normal', setupRunning = false) {
  return { envId: ENV_ID, name: 'Test Repo', status: 'running', mode, setupRunning, issues };
}

module.exports = { withHarness, environmentBody, waitFor, sleep, TOKEN };

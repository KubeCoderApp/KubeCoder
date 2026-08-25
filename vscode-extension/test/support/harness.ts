// The permanent wiring harness over extension.ts (slice 131, R4). It stands up real
// localhost servers for both surfaces the extension dials, loads a FRESH copy of
// extension.ts against the fake host (test/support/fake-vscode.ts), and drives the
// real activate().
//
// Two things it deliberately does not do:
//
//   - **It does not stub `lib/`.** The reads run their real implementations, which is
//     what makes this a wiring harness rather than a second unit suite. Two values are
//     rewritten on the way through, both of them production paths no test can own: the
//     worker's PORT (44556 is fixed in production and held by the live worker inside a
//     dev pod, so no test can bind it) and the env-name DIRECTORY the title's seed is
//     read from (`/run/kubecoder`, which exists — with this pod's own name in it —
//     whenever the suite runs inside a KubeCoder environment). Both seams record what
//     extension.ts passed before rewriting it, and the suite asserts those recordings,
//     so the production host, port, path, timeout and seed directory are pinned rather
//     than bypassed.
//   - **It does not reach host behaviour.** See fake-vscode.ts.
//
// extension.ts holds module-level state (the window id, the in-flight guards, the
// warning item), so every harness loads its own copy of the module and drops it again
// on close.

import * as http from 'node:http';
import type { AddressInfo } from 'node:net';
import { createContext, createFakeVscode } from './fake-vscode';
import type { FakeContextOptions, FakeExtensionContext, FakeHost, FakeWorkspaceFolder } from './fake-vscode';
import type { Environment, EnvIssue, EnvMode } from '../../contracts/contracts';
import type * as entryPoint from '../../extension';
import type { OpenSessionConsumerOptions, OpenSessionSignal } from '../../lib/events';
import type { SessionFetchOptions } from '../../lib/sessions';
import type { ViewerReport, ViewerReporterOptions } from '../../lib/viewers';
import * as realSessions from '../../lib/sessions';
import * as realEvents from '../../lib/events';
import * as realViewers from '../../lib/viewers';
import * as realEnvname from '../../lib/envname';

// Node's module loader, plus the internal the interception below swaps out. @types/node
// declares neither `_load` nor its signature, so the shape is declared here — the whole
// seam rests on it, and a cast would leave the one call it makes unchecked.
interface ModuleLoader {
  _load(
    this: ModuleLoader,
    request: string,
    parent: NodeJS.Module | undefined,
    isMain: boolean
  ): unknown;
}

const Module: ModuleLoader = require('node:module');

// The entry point as this harness drives it. `activate` takes the FAKE context: the
// recorder is a small subset of the real ExtensionContext and can never be assignable to
// it, so the parameter is the fixture's own type while everything else stays bound to
// the real module — a renamed export fails the compile rather than the run.
interface LoadedExtension {
  activate(context: FakeExtensionContext): ReturnType<typeof entryPoint.activate>;
  deactivate: typeof entryPoint.deactivate;
}

const EXTENSION_PATH = require.resolve('../../extension.js');

// The default env-name directory: a path that does not exist, so the seeded display name
// is '' — the unset-name state — unless a test writes a file into a directory of its own.
const NO_ENV_NAME_DIR = '/nonexistent/kubecoder-harness/run';

// The controller values a pod is handed. The token is a sentinel: the suite asserts no
// report ever carries it.
const ENV_ID = 'kubecodertestrepo-a1b2c3';
export const TOKEN = 'fixture-self-action-token';

// An Environment as this fixture sends it: the fields the extension reads, projected off
// the generated declaration so a contract rename breaks the compile rather than the
// fixtures. `issues` is required here — every frame the harness pushes carries one.
export type EnvironmentFixture = Pick<
  Environment,
  'envId' | 'name' | 'status' | 'mode' | 'setupRunning'
> &
  Required<Pick<Environment, 'issues'>>;

// One scripted answer off either localhost surface. `body` is whatever the test wants on
// the wire, including the shapes a reader must refuse: it is serialized, never validated.
export interface ScriptedResponse {
  status: number;
  body: unknown;
}

export interface StartedServer {
  port: number;
  close(): Promise<void>;
}

// The worker's localhost surface as one test owns it.
export interface WorkerState {
  sessions: ScriptedResponse;
  sessionDelayMs: number;
  sessionReads: number;
  eventRequests: string[];
  streams: http.ServerResponse[];
  viewerReports: ViewerReport[];
}

// The controller's surface ① as one test owns it.
export interface ControllerState {
  environment: EnvironmentFixture;
  stateStatus: number;
  stateRequests: string[];
  stateStreams: http.ServerResponse[];
  pushOnRestart: EnvironmentFixture | null;
  restartResponses: ScriptedResponse[];
  stopResponses: ScriptedResponse[];
  restartDelayMs: number;
  restartRequests: RecordedRequest[];
  stopRequests: RecordedRequest[];
  otherRequests: Array<{ method: string | undefined; url: string }>;
  authorizations: Array<string | undefined>;
}

export interface RecordedRequest {
  url: string;
  body: string;
}

export interface HarnessOptions extends FakeContextOptions {
  sessions?: ScriptedResponse;
  sessionDelayMs?: number;
  environment?: EnvironmentFixture;
  stateStatus?: number;
  pushOnRestart?: EnvironmentFixture | null;
  restartResponses?: ScriptedResponse[];
  stopResponses?: ScriptedResponse[];
  restartDelayMs?: number;
  env?: NodeJS.ProcessEnv;
  envNameDir?: string;
  workspaceFolders?: readonly FakeWorkspaceFolder[];
}

export interface Harness {
  host: FakeHost;
  worker: WorkerState;
  controller: ControllerState;
  warnings: string[];
  sessionOptions: Array<SessionFetchOptions | undefined>;
  consumerOptions: OpenSessionConsumerOptions[];
  viewerOptions: ViewerReporterOptions[];
  envNameDirs: string[];
  activate(): ReturnType<typeof entryPoint.activate>;
  readonly windowEnvironment: Array<{ name: string; value: string }>;
  readonly windowId: string;
  settle(): Promise<void>;
  settleState(): Promise<void>;
  pushSignal(signal: OpenSessionSignal): void;
  pushEnvState(env: EnvironmentFixture): void;
  pushEnvFrame(payload: string): void;
  endStreams(): void;
  endStateStreams(): void;
  disposeExtension(): void;
  close(): Promise<void>;
}

// Start an http server on an ephemeral port (listen(0)), the fixture pattern the rest
// of the suite uses. closeAllConnections() is what the SSE stream adds: an idle
// keep-alive or an open event-stream socket would otherwise hold close() indefinitely.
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
          new Promise<void>((done) => {
            server.closeAllConnections();
            server.close(() => done());
          }),
      });
    });
  });
}

// The request line as the server sees it. `IncomingMessage.url` is optional on the type
// because the interface is shared with the client half of an exchange; a request that
// reached a server handler always carries one.
function requestUrl(req: http.IncomingMessage): string {
  return req.url as string;
}

// Wait until predicate() holds or the deadline elapses; rejects on timeout so a missed
// event fails loudly rather than as a silent negative assertion.
export function waitFor(predicate: () => boolean, timeoutMs?: number): Promise<void> {
  const deadline = Date.now() + (timeoutMs || 2000);
  return new Promise<void>((resolve, reject) => {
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

export function sleep(ms: number): Promise<void> {
  return new Promise<void>((resolve) => setTimeout(resolve, ms));
}

// Consume one scripted response. The last entry repeats, so a test scripts only the
// answers it cares about telling apart.
function nextScripted<T>(queue: T[], fallback: T): T {
  if (queue.length === 0) {
    return fallback;
  }
  return queue.length === 1 ? queue[0] : queue.splice(0, 1)[0];
}

// Answer one scripted response, optionally holding it open for delayMs. A held
// response is the only way a test can be inside a call the extension serializes on:
// the request has landed, the flow has not returned, and a second entry point can be
// driven against the guard.
function respond(res: http.ServerResponse, scripted: ScriptedResponse, delayMs?: number): void {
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
function startWorkerServer(state: WorkerState): Promise<StartedServer> {
  return startServer((req, res) => {
    const url = requestUrl(req);
    if (req.method === 'POST' && url === '/local/viewers') {
      let raw = '';
      req.setEncoding('utf8');
      req.on('data', (chunk) => {
        raw += chunk;
      });
      req.on('end', () => {
        const report: ViewerReport = JSON.parse(raw);
        state.viewerReports.push(report);
        res.writeHead(204);
        res.end();
      });
      return;
    }
    if (url.startsWith('/local/sessions/events')) {
      state.eventRequests.push(url);
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.flushHeaders();
      state.streams.push(res);
      return;
    }
    if (url === '/local/sessions') {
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
function pushState(state: ControllerState, env: EnvironmentFixture): void {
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
function startControllerServer(state: ControllerState): Promise<StartedServer> {
  return startServer((req, res) => {
    const url = requestUrl(req);
    if (req.method === 'GET' && url === '/environments/' + ENV_ID + '/state') {
      state.authorizations.push(req.headers.authorization);
      state.stateRequests.push(url);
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
      if (req.method === 'POST' && url.endsWith('/restart')) {
        state.restartRequests.push({ url, body: raw });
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
      if (req.method === 'POST' && url.endsWith('/stop')) {
        state.stopRequests.push({ url, body: raw });
        respond(res, nextScripted(state.stopResponses, { status: 202, body: environmentBody([]) }));
        return;
      }
      state.otherRequests.push({ method: req.method, url });
      res.writeHead(404, { 'content-type': 'application/problem+json' });
      res.end(JSON.stringify({ type: 'not-found', title: 'No such route' }));
    });
  });
}

// Load a fresh extension.js with `vscode` and the three port-bound loopback clients
// supplied by the harness. The interception is scoped to extension.js's own requires: a
// `lib/` module requiring one of these names gets the real one.
function loadExtension(overrides: Record<string, unknown>): LoadedExtension {
  delete require.cache[EXTENSION_PATH];
  const load = Module._load;
  Module._load = function (request, parent, isMain) {
    if (parent && parent.filename === EXTENSION_PATH && Object.hasOwn(overrides, request)) {
      return overrides[request];
    }
    return load.call(this, request, parent, isMain);
  };
  try {
    return require(EXTENSION_PATH);
  } finally {
    Module._load = load;
  }
}

async function startHarness(options?: HarnessOptions): Promise<Harness> {
  const opts = options || {};

  const worker: WorkerState = {
    // The no-sessions default is the body the loopback surface actually sends: a
    // bare `{}`, since `omitempty` drops the empty slice.
    sessions: opts.sessions || { status: 200, body: {} },
    sessionDelayMs: opts.sessionDelayMs || 0,
    sessionReads: 0,
    eventRequests: [],
    streams: [],
    viewerReports: [],
  };
  const controller: ControllerState = {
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

  const { vscode, host } = createFakeVscode();
  const context = createContext(opts);
  host.workspaceFolders = opts.workspaceFolders;

  const sessionOptions: Array<SessionFetchOptions | undefined> = [];
  const consumerOptions: OpenSessionConsumerOptions[] = [];
  const viewerOptions: ViewerReporterOptions[] = [];
  const envNameDirs: string[] = [];

  // The servers are already listening, and a listening server holds the event loop
  // open while `node --test` applies no default timeout: an extension.ts that throws
  // at load would hang the whole run instead of reddening it — which is the regression
  // this harness exists to catch.
  let extension: LoadedExtension;
  try {
    extension = loadExtension({
      vscode,
      './lib/sessions': {
        fetchSessions(callOptions?: SessionFetchOptions) {
          sessionOptions.push(callOptions);
          return realSessions.fetchSessions({ ...callOptions, port: workerServer.port });
        },
      },
      './lib/events': {
        startOpenSessionConsumer(callOptions: OpenSessionConsumerOptions) {
          consumerOptions.push(callOptions);
          return realEvents.startOpenSessionConsumer({
            ...callOptions,
            port: workerServer.port,
          });
        },
        // Passed through untouched: this stream's endpoint is not an option
        // extension.ts hands over but the origin, token and env id it reads from the
        // pod's environment, which the harness sets to the fake controller's — so what
        // it dialled is asserted on the wire rather than off a recorded call.
        startEnvStateConsumer: realEvents.startEnvStateConsumer,
      },
      './lib/viewers': {
        startViewerReporter(callOptions: ViewerReporterOptions) {
          viewerOptions.push(callOptions);
          return realViewers.startViewerReporter({
            ...callOptions,
            port: workerServer.port,
          });
        },
      },
      // The activation seed, redirected at the directory: the real read runs, against a
      // path the test owns rather than the pod's own /run/kubecoder. The directory
      // extension.ts passed is recorded first, the way the worker-port seams above
      // record their options, so the production path is pinned rather than bypassed.
      './lib/envname': {
        readEnvName: (dir: string) => {
          envNameDirs.push(dir);
          return realEnvname.readEnvName(opts.envNameDir || NO_ENV_NAME_DIR);
        },
        ENV_NAME_DIR: realEnvname.ENV_NAME_DIR,
      },
    });
  } catch (err) {
    await workerServer.close();
    await controllerServer.close();
    throw err;
  }

  const envPatch: NodeJS.ProcessEnv = Object.assign(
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
  // The map's `undefined` is a value, not a gap: an entry the process never carried
  // restores by deletion, the same way a patch of `undefined` unsets one.
  const savedEnv = new Map<string, string | undefined>();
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
  const warnings: string[] = [];
  const realWarn = console.warn;
  console.warn = (message: unknown) => {
    warnings.push(String(message));
  };

  let torndown = false;

  const harness: Harness = {
    host,
    worker,
    controller,
    warnings,
    sessionOptions,
    consumerOptions,
    viewerOptions,
    envNameDirs,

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
        delete require.cache[EXTENSION_PATH];
      }
    },
  };

  return harness;
}

// Run body() against a harness and close it whatever happens.
export async function withHarness(
  options: HarnessOptions,
  body: (harness: Harness) => Promise<unknown>
): Promise<void> {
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
export function environmentBody(
  issues: EnvIssue[],
  mode: EnvMode = 'normal',
  setupRunning = false
): EnvironmentFixture {
  return { envId: ENV_ID, name: 'Test Repo', status: 'running', mode, setupRunning, issues };
}

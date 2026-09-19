// The permanent wiring harness over extension.ts. It loads a FRESH copy of the compiled entry
// point with `vscode` supplied by the recorder (fake-vscode.ts), `node:child_process` by a share
// check that spawns nothing, `./lib/clock` by a clock that moves only when a test moves it,
// and — where a test names one — `node:os` by a module answering that platform. It then drives the
// real `activate()`, so what the suite asserts is the wiring: what was registered, published,
// stored, probed and disposed.
//
// The interception is scoped to extension.js's own requires, by comparing resolved absolute
// filenames: a `lib/` module requiring the same name still gets the real one. That compare is why
// the compiled tree has to mirror the sources (tsconfig.json).
//
// The controller is a real HTTP server on an ephemeral loopback port, and the `controllerUrl`
// setting points at it — so the calls the wiring makes go over the wire the client actually
// builds, bearer header and all, rather than past a stubbed client.

import { createContext, createFakeVscode, createHost } from './fake-vscode';
import type { FakeExtensionContext, FakeHost } from './fake-vscode';
import {
  CONFIG_SECTION,
  CONTROLLER_URL_SETTING,
  CREDENTIAL_STATE_CONTEXT_KEY,
  UPDATE_MANIFEST_URL_SETTING,
} from '../../lib/views';
import type * as entryPoint from '../../extension';
import type { Clock, ClockTimer } from '../../lib/clock';
import type { AddressInfo } from 'node:net';
import type { RequestListener, Server, ServerResponse } from 'node:http';

const http: typeof import('node:http') = require('node:http');
const fs: typeof import('node:fs') = require('node:fs');
const os: typeof import('node:os') = require('node:os');
const nodePath: typeof import('node:path') = require('node:path');
const events: typeof import('node:events') = require('node:events');

// Node's module loader, plus the internal the interception swaps out. @types/node declares
// neither `_load` nor its signature, so the shape is declared here — the whole seam rests on it,
// and a cast would leave the one call it makes unchecked.
interface ModuleLoader {
  _load(
    this: ModuleLoader,
    request: string,
    parent: NodeJS.Module | undefined,
    isMain: boolean
  ): unknown;
}

const Module: ModuleLoader = require('node:module');

const EXTENSION_PATH = require.resolve('../../extension.js');

// The entry point as this harness drives it. `activate` takes the FAKE context: the recorder is a
// small subset of the real ExtensionContext and can never be assignable to it, so the parameter is
// the fixture's own type while the return type stays bound to the real module — a renamed export
// fails the compile rather than the run.
interface LoadedExtension {
  activate(context: FakeExtensionContext): ReturnType<typeof entryPoint.activate>;
}

// What the fake controller recorded off a request. Every member is optional because the recording
// is what a test then asserts, absences included.
export interface SeenRequest {
  method?: string;
  url?: string;
  authorization?: string;
  accept?: string;
  // The request body as it crossed the socket, or undefined where none was written.
  body?: string;
}

// The fleet stream as a test scripts it. `GET /stream` is answered apart from every other route:
// a 200 opens a connection this object then holds and can push frames down, and any other status
// is answered from `body` like any other refusal.
export interface FakeStream {
  status: number;
  body: unknown;
  // Connections the server has opened, counted across reconnects.
  connections: number;
  // Writes one frame — `event:` plus one line of compact JSON — to every open connection.
  push(event: string, data: unknown): void;
  // Ends every open connection, the way a controller restart does.
  drop(): void;
  // How many connections the server is holding right now. A window that has ended its
  // subscription leaves none.
  holding(): number;
}

// One route's scripted answer. `headers` is what the two `open` redirects are scripted with: the
// client reads their `Location` and never follows it, so the header IS the answer.
export interface FakeAnswer {
  status: number;
  body: unknown;
  headers?: Record<string, string>;
}

// What one route answers.
export type FakeRoute = FakeAnswer;

// The controller as one test owns it: what it saw, and what it answers next. A test rewrites
// `answer` between calls to script a sequence, and puts an entry in `routes` where one route has
// to answer differently from the rest.
//
// THE ROUTE KEY, stated once and referred to from every other declaration: the path as the client
// asks for it, or `'<METHOD> <path>'` where two verbs share one path — which is exactly the
// tunnel's start and its status. The method-scoped key is looked up first.
export interface FakeController {
  port: number;
  requests: SeenRequest[];
  answer: FakeAnswer;
  routes: Map<string, FakeRoute>;
  stream: FakeStream;
  // Paths whose answers this server holds back. A request to one is recorded like any other and
  // then left unanswered — which is what puts a call IN FLIGHT for as long as a test needs it
  // there. Keyed the way `routes` is.
  hold: Set<string>;
  // Answers everything held so far and stops holding. A test that never holds never calls it.
  release(): void;
}

export interface HarnessOptions {
  // Seeded into the window's secret storage before activation, by SecretStorage key.
  secrets?: Record<string, string>;
  // Holds activation's SecretStorage read in flight until `host.releaseSecretRead()`. The
  // harness then returns with nothing published yet, so a test can drive the window that read
  // leaves open.
  holdSecretRead?: boolean;
  // Rejects the named SecretStorage calls with this message, the way a keychain that will not
  // unlock does. `get` is activation's read; `store` and `delete` are the two writes behind a
  // press.
  secretErrors?: { get?: string; store?: string; delete?: string };
  // Settings by full id. `kubecoderDesktop.controllerUrl` defaults to the fake controller.
  settings?: Record<string, unknown>;
  inputBoxAnswers?: Array<string | undefined>;
  // Scripted answers to the modal confirmations, one per `showInformationMessage` in order.
  messageAnswers?: Array<string | undefined>;
  // The same, for `showWarningMessage` — the destructive verbs' confirmation channel.
  warningAnswers?: Array<string | undefined>;
  // What the operator taps in each `showQuickPick`, by INDEX into the list the extension composed.
  // Absent, the picker is dismissed.
  quickPickAnswers?: Array<number | undefined>;
  // What the desktop answers each `env.openExternal`, in order. Absent, it takes them.
  openExternalAnswers?: boolean[];
  // The window's remote authority, as its first workspace folder carries it. Absent, the window
  // has no folder open and is attached to nothing.
  workspaceAuthority?: string;
  controller?: FakeAnswer;
  // Scripted answers per route, keyed as `FakeController.routes` documents. Anything unlisted
  // falls to `controller`.
  routes?: Record<string, FakeRoute>;
  // The version this window is RUNNING, as its own manifest carries it — what the self-update
  // compares the published manifest against.
  installedVersion?: string;
  // Where the self-update reads its version manifest, as a PATH on the fake controller: the
  // harness composes the origin once it knows its own port, which a caller-written setting cannot.
  // Absent, the setting holds nothing and the window checks for no update at all.
  updateManifestPath?: string;
  // What `GET /stream` answers. Absent, it opens.
  stream?: FakeAnswer;
  // The connect seed: frames the server writes in the SAME socket write as the response headers,
  // which is what the controller's own hub does — it fills a subscriber's slots before it yields,
  // so uvicorn flushes the headers and the first frames as one write. Node prepends the headers
  // to the first chunk, so these reach the client's reader before the dial's promise has resumed
  // whoever awaited it.
  streamSeed?: Array<{ event: string; data: unknown }>;
  // The platform the entry point reads (`os.platform()`, which decides how the file share opens).
  // Absent, it reads the real one — so a test over a platform-specific branch names the platform
  // it is about rather than the one the suite happens to run on.
  platform?: NodeJS.Platform;
  // The exit code every Windows share check answers with, the way `cmd /c dir` of an unreachable
  // share does. Absent, it answers 0 — a share that opened.
  shareCheckExit?: number;
  // Fails every share check the way a command that could not be STARTED does, with this message.
  // Takes precedence over the exit code, since nothing ever ran to produce one.
  shareCheckStartError?: string;
  // Holds every share check unanswered until `harness.shareCheck.answer()`, which is what a test
  // over the notice, the ceiling or the cancel drives the wait through.
  holdShareCheck?: boolean;
  // The wall-clock time the harness clock starts at. Absent, zero.
  clockAt?: number;
}

// The clock the entry point sees, as a test steps it. It starts at `clockAt` and moves only in
// `advance` and `sleep`, so the capacity panel's five-minute tick and the ten-second gap under it
// are asserted in a few milliseconds — and a timer the extension left behind is a `pending()` that
// never reaches zero.
export interface HarnessClock {
  now(): number;
  // Timers the extension is holding right now.
  pending(): number;
  // How long until the soonest timer comes due, Infinity where none is held. What a PACED read is
  // witnessed by: one the panel held back is a timer due when its gap is, where one that went is a
  // request crossing the loopback and leaves no timer behind while it is in flight — so this
  // answers now what a request count only answers once the request has landed.
  nextDueIn(): number;
  // Moves the clock on, firing each timer that comes due AT the time it comes due — so a callback
  // that schedules another timer sees the clock the real one would have seen. Yields after each,
  // which is what lets the read a fired timer started reach the controller.
  advance(deltaMs: number): Promise<void>;
  // Moves the wall clock on as a machine asleep for that long sees it: every timer held keeps the
  // time it had left, so none fires until `advance` moves the clock on after it.
  sleep(deltaMs: number): void;
}

interface PendingTimer {
  at: number;
  run: () => void;
}

function createClock(start: number): { module: unknown; handle: HarnessClock } {
  let current = start;
  let nextId = 0;
  const timers = new Map<number, PendingTimer>();
  const clock: Clock = {
    now: (): number => current,
    after(delayMs: number, run: () => void): ClockTimer {
      const id = nextId;
      nextId += 1;
      timers.set(id, { at: current + delayMs, run });
      return {
        cancel(): void {
          timers.delete(id);
        },
      };
    },
  };
  const handle: HarnessClock = {
    now: (): number => current,
    pending: (): number => timers.size,
    nextDueIn(): number {
      let soonest = Infinity;
      for (const timer of timers.values()) {
        soonest = Math.min(soonest, timer.at - current);
      }
      return soonest;
    },
    async advance(deltaMs: number): Promise<void> {
      const target = current + deltaMs;
      for (;;) {
        let dueId: number | undefined;
        let due: PendingTimer | undefined;
        for (const [id, timer] of timers) {
          if (timer.at <= target && (due === undefined || timer.at < due.at)) {
            dueId = id;
            due = timer;
          }
        }
        if (dueId === undefined || due === undefined) {
          break;
        }
        timers.delete(dueId);
        current = due.at;
        due.run();
        await settle();
      }
      current = target;
    },
    sleep(deltaMs: number): void {
      current += deltaMs;
      for (const timer of timers.values()) {
        timer.at += deltaMs;
      }
    },
  };
  return { module: { systemClock: clock }, handle };
}

// One command the entry point ran, as a test reads it back: what it spawned, and the two options
// that keep the check invisible and unstallable — no console window, and no pipe for the command's
// output to fill.
export interface ShareCheckRun {
  file: string;
  args: string[];
  windowsHide: unknown;
  stdio: unknown;
}

// The Windows share check as a test reads and drives it. Nothing here spawns anything: the runs are
// what the entry point asked to run, and `answer` settles a run the harness is holding open — which
// is the only way to be inside the check's own wait when the clock moves.
export interface ShareCheckRecorder {
  // The commands the entry point ran, in order.
  runs: ShareCheckRun[];
  // The runs it killed, in the order it killed them — the same objects `runs` holds, so a test
  // names the run it expects to be dead rather than counting.
  killed: ShareCheckRun[];
  // Exits the oldest held run: 0 is a share that answered, anything else a share it did not reach.
  answer(exitCode: number): void;
}

// The `node:child_process` the entry point sees, which carries `spawn` and nothing else — the one
// call the check makes. Every child settles on a microtask, so the entry point's own listeners are
// attached before anything it would miss fires.
function createShareCheck(options: HarnessOptions | undefined): {
  module: unknown;
  handle: ShareCheckRecorder;
} {
  const runs: ShareCheckRun[] = [];
  const killed: ShareCheckRun[] = [];
  const hold = options !== undefined && options.holdShareCheck === true;
  const startError = options && options.shareCheckStartError;
  const exit = options && options.shareCheckExit;
  // Each held run's exit, oldest first.
  const held: Array<(exitCode: number) => void> = [];
  const module = {
    spawn(file: string, args: string[], spawnOptions: Record<string, unknown>): unknown {
      const run: ShareCheckRun = {
        file,
        args,
        windowsHide: spawnOptions.windowsHide,
        stdio: spawnOptions.stdio,
      };
      runs.push(run);
      const child = new events.EventEmitter();
      const exits = (exitCode: number): void => {
        queueMicrotask(() => child.emit('close', exitCode));
      };
      if (hold) {
        held.push(exits);
      } else if (startError !== undefined) {
        queueMicrotask(() => child.emit('error', new Error(startError)));
      } else {
        exits(exit === undefined ? 0 : exit);
      }
      return Object.assign(child, {
        kill(): boolean {
          killed.push(run);
          return true;
        },
      });
    },
  };
  const handle: ShareCheckRecorder = {
    runs,
    killed,
    answer(exitCode: number): void {
      const pending = held.shift();
      if (pending === undefined) {
        throw new Error('no share check is being held');
      }
      pending(exitCode);
    },
  };
  return { module, handle };
}

export interface Harness {
  host: FakeHost;
  context: FakeExtensionContext;
  controller: FakeController;
  // The clock the entry point paces the capacity panel by (lib/clock.ts).
  clock: HarnessClock;
  // The window's global storage, as a real directory: what the self-update downloads a VSIX into,
  // and what a test reads the downloaded file back out of. Removed by `close()`.
  storageDir: string;
  // The Windows share check: what the entry point ran and killed, and the handle that settles a
  // held run.
  shareCheck: ShareCheckRecorder;
  // Invokes a contributed command the way the palette does, and resolves when it is done.
  invoke(commandId: string, ...args: unknown[]): Promise<unknown>;
  // Disposes every subscription activation pushed, drops this harness's module copy and shuts the
  // controller down. Callers run it in a `finally`, and a test that closes to observe the
  // disposals calls it first — so it has to be idempotent for the recorded disposal counts to
  // mean anything.
  close(): Promise<void>;
}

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

function listen(handler: RequestListener): Promise<{ server: Server; port: number }> {
  return new Promise((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, '127.0.0.1', () => {
      // A listening TCP server's address() is an AddressInfo; the union in the platform types is
      // the Unix-socket half of the same call.
      const { port } = server.address() as AddressInfo;
      resolve({ server, port });
    });
  });
}

// Polls until `predicate` holds. Activation starts its SecretStorage read and returns, so the
// state it publishes lands a tick or two later; nothing here can await a promise the extension
// did not hand back.
export function waitFor(predicate: () => boolean, description: string): Promise<void> {
  // A resource-constrained CI agent can stretch a tick well past what a dev machine needs, so the
  // deadline is generous; nothing here waits anywhere near this long once the predicate is true.
  const deadline = Date.now() + 10000;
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

// Yields until everything already pending has run: an awaited `setImmediate` fires after the
// microtask queue is drained, and the fake host answers in microtasks throughout.
export function settle(): Promise<void> {
  return new Promise((resolve) => setImmediate(resolve));
}

export async function startHarness(options?: HarnessOptions): Promise<Harness> {
  const controllerAnswer = (options && options.controller) || { status: 200, body: { items: [] } };
  const requests: SeenRequest[] = [];
  // The stream connections this server is holding open. A connection leaves the list when its
  // socket closes, which is what the extension's own disposal does to it.
  const held: ServerResponse[] = [];
  const streamAnswer = (options && options.stream) || { status: 200, body: {} };
  const streamSeed = (options && options.streamSeed) || [];
  const frameText = (event: string, data: unknown): string =>
    'event: ' + event + '\ndata: ' + JSON.stringify(data) + '\n\n';
  const stream: FakeStream = {
    status: streamAnswer.status,
    body: streamAnswer.body,
    connections: 0,
    push(event: string, data: unknown): void {
      const frame = frameText(event, data);
      for (const open of [...held]) {
        open.write(frame);
      }
    },
    drop(): void {
      for (const open of [...held]) {
        open.end();
      }
    },
    holding(): number {
      return held.length;
    },
  };
  const routes = new Map<string, FakeRoute>(Object.entries((options && options.routes) || {}));
  const hold = new Set<string>();
  // Requests this server took and did not answer, in the order they arrived.
  const heldRequests: Array<() => void> = [];
  const controller: FakeController = {
    port: 0,
    requests,
    answer: controllerAnswer,
    routes,
    stream,
    hold,
    release(): void {
      hold.clear();
      const pending = heldRequests.splice(0, heldRequests.length);
      for (const answer of pending) {
        answer();
      }
    },
  };

  const { server, port } = await listen((req, res) => {
    let payload = '';
    req.setEncoding('utf8');
    req.on('data', (chunk: string) => {
      payload += chunk;
    });
    req.on('end', () => {
      requests.push({
        method: req.method,
        url: req.url,
        authorization: req.headers.authorization,
        accept: req.headers.accept,
        body: payload === '' ? undefined : payload,
      });
      if (req.url === '/stream' && stream.status === 200) {
        res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
        // The dial's outcome is decided on the response headers alone, so the keepalive is what
        // makes this a stream that has OPENED rather than one still buffered in the server. The
        // connect seed rides that same write, the way the controller's does.
        res.write(
          ': keepalive\n\n' + streamSeed.map((seed) => frameText(seed.event, seed.data)).join('')
        );
        stream.connections += 1;
        held.push(res);
        res.on('close', () => {
          const index = held.indexOf(res);
          if (index !== -1) {
            held.splice(index, 1);
          }
        });
        return;
      }
      const path = req.url || '';
      const answer =
        req.url === '/stream'
          ? stream
          : routes.get(req.method + ' ' + path) || routes.get(path) || controller.answer;
      const ok = answer.status >= 200 && answer.status < 300;
      const send = (): void => {
        res.writeHead(answer.status, {
          'content-type': ok ? 'application/json' : 'application/problem+json',
          ...((answer as FakeAnswer).headers || {}),
        });
        const body = answer.body;
        res.end(typeof body === 'string' ? body : JSON.stringify(body));
      };
      if (hold.has(req.method + ' ' + path) || hold.has(path)) {
        heldRequests.push(send);
        return;
      }
      send();
    });
  });
  controller.port = port;

  const settings: Record<string, unknown> = {
    [CONFIG_SECTION + '.' + CONTROLLER_URL_SETTING]: 'http://127.0.0.1:' + port,
    ...(options && options.updateManifestPath
      ? {
          [CONFIG_SECTION + '.' + UPDATE_MANIFEST_URL_SETTING]:
            'http://127.0.0.1:' + port + options.updateManifestPath,
        }
      : {}),
    ...((options && options.settings) || {}),
  };
  const host = createHost({
    secrets: options && options.secrets,
    holdSecretRead: options && options.holdSecretRead,
    secretErrors: options && options.secretErrors,
    settings,
    inputBoxAnswers: options && options.inputBoxAnswers,
    messageAnswers: options && options.messageAnswers,
    warningAnswers: options && options.warningAnswers,
    quickPickAnswers: options && options.quickPickAnswers,
    openExternalAnswers: options && options.openExternalAnswers,
    workspaceAuthority: options && options.workspaceAuthority,
  });
  const storageDir = await fs.promises.mkdtemp(
    nodePath.join(os.tmpdir(), 'kubecoder-desktop-harness-')
  );
  const context = createContext(host, {
    installedVersion: options && options.installedVersion,
    globalStorageDir: storageDir,
  });
  const shareCheck = createShareCheck(options);
  const clock = createClock((options && options.clockAt) || 0);
  const overrides: Record<string, unknown> = {
    vscode: createFakeVscode(host),
    'node:child_process': shareCheck.module,
    './lib/clock': clock.module,
  };
  const platform = options && options.platform;
  if (platform !== undefined) {
    overrides['node:os'] = { ...os, platform: (): NodeJS.Platform => platform };
  }
  const extension = loadExtension(overrides);
  extension.activate(context);

  // Activation publishes `none` synchronously and its SecretStorage read publishes again when it
  // lands, so the SECOND publication is the settled state every test asserts against — except a
  // test that holds the read open on purpose.
  if (!(options && options.holdSecretRead)) {
    await waitFor(
      () =>
        host.contexts.filter((entry) => entry.key === CREDENTIAL_STATE_CONTEXT_KEY).length >= 2,
      "activation's storage read to publish the credential state"
    );
  }

  let closed = false;
  return {
    host,
    context,
    controller,
    clock: clock.handle,
    storageDir,
    shareCheck: shareCheck.handle,
    invoke(commandId: string, ...args: unknown[]): Promise<unknown> {
      const recorded = host.commands.find((entry) => entry.id === commandId);
      if (recorded === undefined) {
        throw new Error(commandId + ' was not registered');
      }
      return Promise.resolve(recorded.callback(...args));
    },
    close(): Promise<void> {
      if (closed) {
        return Promise.resolve();
      }
      closed = true;
      // Before the disposals: a call the test parked in `hold` is a socket the shutdown below
      // would otherwise wait out.
      controller.release();
      for (const subscription of context.subscriptions) {
        subscription.dispose();
      }
      delete require.cache[EXTENSION_PATH];
      fs.rmSync(storageDir, { recursive: true, force: true });
      return new Promise((resolve) => {
        // Every socket, not just the ones still in flight: a finished call leaves its socket in
        // Node's global keep-alive pool, and `server.close()` alone waits out the pool's own
        // timeout on any that went idle after it was called.
        server.closeAllConnections();
        server.close(() => resolve());
      });
    },
  };
}

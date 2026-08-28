// The permanent wiring harness over extension.ts. It loads a FRESH copy of the compiled entry
// point with `vscode` supplied by the recorder (fake-vscode.ts) and drives the real `activate()`,
// so what the suite asserts is the wiring — what was registered, published, stored and disposed.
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
} from '../../lib/views';
import type * as entryPoint from '../../extension';
import type { AddressInfo } from 'node:net';
import type { RequestListener, Server } from 'node:http';

const http: typeof import('node:http') = require('node:http');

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
}

// The controller as one test owns it: what it saw, and what it answers next. A test rewrites
// `answer` between calls to script a sequence.
export interface FakeController {
  port: number;
  requests: SeenRequest[];
  answer: { status: number; body: unknown };
}

export interface HarnessOptions {
  // Seeded into the window's secret storage before activation, by SecretStorage key.
  secrets?: Record<string, string>;
  // Holds activation's SecretStorage read in flight until `host.releaseSecretRead()`. The
  // harness then returns with nothing published yet, so a test can drive the window that read
  // leaves open.
  holdSecretRead?: boolean;
  // Settings by full id. `kubecoderDesktop.controllerUrl` defaults to the fake controller.
  settings?: Record<string, unknown>;
  inputBoxAnswers?: Array<string | undefined>;
  controller?: { status: number; body: unknown };
}

export interface Harness {
  host: FakeHost;
  context: FakeExtensionContext;
  controller: FakeController;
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

// Yields until everything already pending has run: an awaited `setImmediate` fires after the
// microtask queue is drained, and the fake host answers in microtasks throughout.
export function settle(): Promise<void> {
  return new Promise((resolve) => setImmediate(resolve));
}

export async function startHarness(options?: HarnessOptions): Promise<Harness> {
  const controllerAnswer = (options && options.controller) || { status: 200, body: { items: [] } };
  const requests: SeenRequest[] = [];
  const controller: FakeController = { port: 0, requests, answer: controllerAnswer };

  const { server, port } = await listen((req, res) => {
    req.resume();
    req.on('end', () => {
      requests.push({
        method: req.method,
        url: req.url,
        authorization: req.headers.authorization,
        accept: req.headers.accept,
      });
      const ok = controller.answer.status >= 200 && controller.answer.status < 300;
      res.writeHead(controller.answer.status, {
        'content-type': ok ? 'application/json' : 'application/problem+json',
      });
      const body = controller.answer.body;
      res.end(typeof body === 'string' ? body : JSON.stringify(body));
    });
  });
  controller.port = port;

  const settings: Record<string, unknown> = {
    [CONFIG_SECTION + '.' + CONTROLLER_URL_SETTING]: 'http://127.0.0.1:' + port,
    ...((options && options.settings) || {}),
  };
  const host = createHost({
    secrets: options && options.secrets,
    holdSecretRead: options && options.holdSecretRead,
    settings,
    inputBoxAnswers: options && options.inputBoxAnswers,
  });
  const context = createContext(host);
  const extension = loadExtension({ vscode: createFakeVscode(host) });
  extension.activate(context);

  // Activation's SecretStorage read decides the panel's first state, and every test asserts
  // against a settled one — except a test that holds the read open on purpose.
  if (!(options && options.holdSecretRead)) {
    await waitFor(
      () => host.contexts.some((entry) => entry.key === CREDENTIAL_STATE_CONTEXT_KEY),
      'activation to publish the credential state'
    );
  }

  let closed = false;
  return {
    host,
    context,
    controller,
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
      for (const subscription of context.subscriptions) {
        subscription.dispose();
      }
      delete require.cache[EXTENSION_PATH];
      return new Promise((resolve) => {
        server.close(() => resolve());
      });
    },
  };
}

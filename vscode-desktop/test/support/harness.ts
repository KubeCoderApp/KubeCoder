// The permanent wiring harness over extension.ts. It loads a FRESH copy of the compiled entry
// point with `vscode` supplied by the recorder (fake-vscode.ts) and drives the real `activate()`,
// so what the suite asserts is the wiring — what was registered and what was disposed.
//
// The interception is scoped to extension.js's own requires, by comparing resolved absolute
// filenames: a `lib/` module requiring the same name still gets the real one. That compare is why
// the compiled tree has to mirror the sources (tsconfig.json).

import { createContext, createFakeVscode } from './fake-vscode';
import type { FakeExtensionContext, FakeHost } from './fake-vscode';
import type * as entryPoint from '../../extension';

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

export interface Harness {
  host: FakeHost;
  context: FakeExtensionContext;
  // Disposes every subscription activation pushed and drops this harness's module copy. Callers
  // run it in a `finally`, and a test that closes to observe the disposals calls it first — so it
  // has to be idempotent for the recorded disposal counts to mean anything.
  close(): void;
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

export function startHarness(): Harness {
  const { vscode, host } = createFakeVscode();
  const context = createContext();
  const extension = loadExtension({ vscode });
  extension.activate(context);

  let closed = false;
  return {
    host,
    context,
    close(): void {
      if (closed) {
        return;
      }
      closed = true;
      for (const subscription of context.subscriptions) {
        subscription.dispose();
      }
      delete require.cache[EXTENSION_PATH];
    },
  };
}

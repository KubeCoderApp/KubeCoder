// The fake VS Code host the extension.ts wiring harness drives the real `activate()` against.
// It is a RECORDER, not a simulator: every host call is captured as plain data and every value
// handed back is scripted here, so an assertion says what the extension ASKED the host for —
// never what a real host did with it. What a real Activity Bar container renders, what welcome
// contents a context key actually reveals, and whether a registered view ever paints, is host
// behaviour and is not reachable from here.
//
// The recorder is a small subset of the real host module and is NOT assignable to it, so its
// surface is declared here rather than borrowed from `vscode`. The shapes the extension hands it
// cross by type-only import, so a mistyped seam member is caught where it is built.

import type * as vscode from 'vscode';

// One `createTreeView` call, as the extension made it.
export interface RecordedTreeView {
  viewId: string;
  options: vscode.TreeViewOptions<unknown>;
  disposals: number;
}

// One `registerCommand` call. The callback is kept so a test can invoke the command the way the
// palette does.
export interface RecordedCommand {
  id: string;
  callback: (...args: unknown[]) => unknown;
  disposals: number;
}

// One `setContext`, in the order it was published: the last one for a key is what the manifest's
// `when` clauses would be evaluating against.
export interface RecordedContext {
  key: string;
  value: unknown;
}

export interface FakeHost {
  treeViews: RecordedTreeView[];
  commands: RecordedCommand[];
  contexts: RecordedContext[];
  inputBoxes: vscode.InputBoxOptions[];
  // Scripted answers to `showInputBox`, one per call in order. A call past the end answers
  // undefined — which is what a dismissed box does, so an unscripted test is a dismissed one.
  inputBoxAnswers: Array<string | undefined>;
  warnings: string[];
  // Settings by their full id (`<section>.<key>`), the way the manifest declares them.
  settings: Map<string, unknown>;
  // The window's secret storage, as it stands. Asserting on this is asserting on what the
  // extension put in front of the host, which is the whole of what it stores.
  secrets: Map<string, string>;
}

// The subset of SecretStorage the extension touches. The real one carries an `onDidChange` this
// extension does not subscribe to.
export interface FakeSecretStorage {
  get(key: string): Promise<string | undefined>;
  store(key: string, value: string): Promise<void>;
  delete(key: string): Promise<void>;
}

// The subset of ExtensionContext the entry point touches.
export interface FakeExtensionContext {
  subscriptions: Array<{ dispose(): void }>;
  secrets: FakeSecretStorage;
}

export interface FakeHostSeed {
  secrets?: Record<string, string>;
  settings?: Record<string, unknown>;
  inputBoxAnswers?: Array<string | undefined>;
}

export function createHost(seed?: FakeHostSeed): FakeHost {
  return {
    treeViews: [],
    commands: [],
    contexts: [],
    inputBoxes: [],
    inputBoxAnswers: seed && seed.inputBoxAnswers ? seed.inputBoxAnswers.slice() : [],
    warnings: [],
    settings: new Map(Object.entries((seed && seed.settings) || {})),
    secrets: new Map(Object.entries((seed && seed.secrets) || {})),
  };
}

export function createContext(host: FakeHost): FakeExtensionContext {
  return {
    subscriptions: [],
    secrets: {
      get(key: string): Promise<string | undefined> {
        return Promise.resolve(host.secrets.get(key));
      },
      store(key: string, value: string): Promise<void> {
        host.secrets.set(key, value);
        return Promise.resolve();
      },
      delete(key: string): Promise<void> {
        host.secrets.delete(key);
        return Promise.resolve();
      },
    },
  };
}

// The last value published on a context key, or undefined if the extension never published one.
export function publishedContext(host: FakeHost, key: string): unknown {
  for (let i = host.contexts.length - 1; i >= 0; i -= 1) {
    if (host.contexts[i].key === key) {
      return host.contexts[i].value;
    }
  }
  return undefined;
}

export function createFakeVscode(host: FakeHost): unknown {
  return {
    window: {
      createTreeView(viewId: string, options: vscode.TreeViewOptions<unknown>): { dispose(): void } {
        const recorded: RecordedTreeView = { viewId, options, disposals: 0 };
        host.treeViews.push(recorded);
        return {
          dispose(): void {
            recorded.disposals += 1;
          },
        };
      },
      showInputBox(options: vscode.InputBoxOptions): Promise<string | undefined> {
        host.inputBoxes.push(options);
        return Promise.resolve(host.inputBoxAnswers.shift());
      },
      showWarningMessage(message: string): Promise<undefined> {
        host.warnings.push(message);
        return Promise.resolve(undefined);
      },
    },
    commands: {
      registerCommand(
        id: string,
        callback: (...args: unknown[]) => unknown
      ): { dispose(): void } {
        const recorded: RecordedCommand = { id, callback, disposals: 0 };
        host.commands.push(recorded);
        return {
          dispose(): void {
            recorded.disposals += 1;
          },
        };
      },
      // `setContext` is the only workbench command this extension executes, and the only one
      // recorded. Anything else reaching here answers undefined and is not.
      executeCommand(command: string, ...args: unknown[]): Promise<undefined> {
        if (command === 'setContext') {
          host.contexts.push({ key: args[0] as string, value: args[1] });
        }
        return Promise.resolve(undefined);
      },
    },
    workspace: {
      getConfiguration(section: string): { get(key: string): unknown } {
        return {
          get(key: string): unknown {
            return host.settings.get(section + '.' + key);
          },
        };
      },
    },
  };
}

// The fake VS Code host the extension.ts wiring harness drives the real `activate()` against.
// It is a RECORDER, not a simulator: every host call is captured as plain data and every value
// handed back is scripted here, so an assertion says what the extension ASKED the host for —
// never what a real host did with it. What a real Activity Bar container renders, and whether a
// registered view ever paints, is host behaviour and is not reachable from here.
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

export interface FakeHost {
  treeViews: RecordedTreeView[];
}

// The subset of ExtensionContext the entry point touches.
export interface FakeExtensionContext {
  subscriptions: Array<{ dispose(): void }>;
}

export function createContext(): FakeExtensionContext {
  return { subscriptions: [] };
}

export function createFakeVscode(): { vscode: unknown; host: FakeHost } {
  const host: FakeHost = { treeViews: [] };
  const fake = {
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
    },
  };
  return { vscode: fake, host };
}

import * as vscode from 'vscode';
import { CAPACITY_VIEW_ID, ENVIRONMENTS_VIEW_ID } from './lib/views';

// A tree with no rows. Both contributed views are registered from activation: a view the
// manifest contributes and no provider ever registers against renders a loading spinner
// that never resolves.
class EmptyTree implements vscode.TreeDataProvider<never> {
  getChildren(): never[] {
    return [];
  }

  getTreeItem(element: never): vscode.TreeItem {
    return element;
  }
}

export function activate(context: vscode.ExtensionContext): void {
  for (const viewId of [ENVIRONMENTS_VIEW_ID, CAPACITY_VIEW_ID]) {
    context.subscriptions.push(
      vscode.window.createTreeView(viewId, { treeDataProvider: new EmptyTree() })
    );
  }
}

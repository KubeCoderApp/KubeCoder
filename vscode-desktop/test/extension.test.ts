import { test } from 'node:test';
import * as assert from 'node:assert';
import { startHarness } from './support/harness';
import { CAPACITY_VIEW_ID, ENVIRONMENTS_VIEW_ID } from '../lib/views';

// The manifest contributes both views; a view no provider registers against renders a loading
// spinner that never resolves, so activation has to register both — under the ids the manifest
// names, which test/manifest.test.ts pins against these same constants.
test('activation registers a provider for both contributed views', () => {
  const harness = startHarness();
  try {
    assert.deepStrictEqual(
      harness.host.treeViews.map((view) => view.viewId),
      [ENVIRONMENTS_VIEW_ID, CAPACITY_VIEW_ID]
    );
    for (const view of harness.host.treeViews) {
      assert.deepStrictEqual(view.options.treeDataProvider.getChildren(), []);
    }
  } finally {
    harness.close();
  }
});

// Every registration is the host's to dispose: activation pushes each into `subscriptions` rather
// than holding it at module scope, so an unloaded extension leaves no view behind.
test('every registration is disposed with the extension context', () => {
  const harness = startHarness();
  try {
    assert.strictEqual(harness.context.subscriptions.length, harness.host.treeViews.length);
    assert.deepStrictEqual(
      harness.host.treeViews.map((view) => view.disposals),
      [0, 0]
    );

    harness.close();

    assert.deepStrictEqual(
      harness.host.treeViews.map((view) => view.disposals),
      [1, 1]
    );
  } finally {
    harness.close();
  }
});

import { test } from 'node:test';
import * as assert from 'node:assert';
import * as fs from 'node:fs';
import * as path from 'node:path';
import {
  CAPACITY_VIEW_ID,
  COMMAND_PREFIX,
  ENVIRONMENTS_VIEW_ID,
  VIEW_CONTAINER_ID,
} from '../lib/views';

// What these assertions read off each manifest. Only the members compared below are named: a
// manifest carries more, and naming what is not read would invite an assertion that drifts.
interface ContributedView {
  id: string;
  name: string;
}

interface ContributedContainer {
  id: string;
  title: string;
  icon: string;
}

interface ContributedCommand {
  command: string;
}

interface DesktopManifest {
  publisher: string;
  name: string;
  main: string;
  extensionKind: string[];
  dependencies?: Record<string, string>;
  contributes: {
    viewsContainers: { activitybar: ContributedContainer[] };
    views: Record<string, ContributedView[]>;
    commands?: ContributedCommand[];
  };
}

interface InPodManifest {
  publisher: string;
  name: string;
  contributes: { commands?: ContributedCommand[] };
}

// Both manifests are read from the SOURCE tree: the suite runs from the compiled mirror under
// out/, so this subproject's own sits two levels up rather than one (tsconfig.json), and the
// in-pod extension's one further. They are required rather than imported because those paths
// resolve from the emitted file, not from this one.
const manifest: DesktopManifest = require('../../package.json');
const inPod: InPodManifest = require('../../../vscode-extension/package.json');

const PROJECT_DIR = path.resolve(__dirname, '../..');

// R1: the extension runs UI-side, in the operator's local VS Code, so it is reachable in a window
// attached to no remote at all. `workspace` — the in-pod extension's kind — would put it in the
// remote extension host and make it exactly the thing this slice exists not to be.
test('runs UI-side', () => {
  assert.deepStrictEqual(manifest.extensionKind, ['ui']);
  assert.strictEqual(manifest.main, './out/extension.js');
});

// R1/R9: one Activity Bar container of its own, holding two views — the environment tree, then
// capacity at the bottom. The order is the manifest's and is what puts capacity last.
test('contributes one activity bar container holding the two views, capacity last', () => {
  const containers = manifest.contributes.viewsContainers.activitybar;
  assert.strictEqual(containers.length, 1);
  assert.strictEqual(containers[0].id, VIEW_CONTAINER_ID);
  assert.strictEqual(containers[0].icon, 'media/kubecoder-activitybar.svg');
  assert.ok(fs.existsSync(path.join(PROJECT_DIR, containers[0].icon)), 'the container icon is missing');

  assert.deepStrictEqual(Object.keys(manifest.contributes.views), [VIEW_CONTAINER_ID]);
  assert.deepStrictEqual(
    manifest.contributes.views[VIEW_CONTAINER_ID].map((view) => view.id),
    [ENVIRONMENTS_VIEW_ID, CAPACITY_VIEW_ID]
  );
});

// R11: no refresh affordance anywhere — not a command, not a view-title button, not a menu entry.
// The whole `contributes` block is searched, so the rule holds over contributions this phase does
// not yet make.
test('contributes no refresh affordance', () => {
  assert.doesNotMatch(JSON.stringify(manifest.contributes), /refresh/i);
});

// Both extensions run in the same window, and a window has one command registry across its two
// extension hosts. The extension ids must differ and no command id may be contributed twice.
test('cannot collide with the in-pod extension in one window', () => {
  assert.notStrictEqual(
    manifest.publisher + '.' + manifest.name,
    inPod.publisher + '.' + inPod.name
  );

  const inPodCommands = (inPod.contributes.commands || []).map((entry) => entry.command);
  for (const entry of manifest.contributes.commands || []) {
    assert.ok(
      entry.command.startsWith(COMMAND_PREFIX),
      entry.command + ' does not carry the ' + COMMAND_PREFIX + ' prefix'
    );
    assert.ok(!inPodCommands.includes(entry.command), entry.command + ' is contributed twice');
  }
});

// The compiled tree is the whole of what ships: only the host-provided `vscode` module is
// available at runtime.
test('declares no runtime dependency', () => {
  assert.strictEqual(manifest.dependencies, undefined);
});

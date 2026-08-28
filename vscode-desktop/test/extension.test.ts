import { test } from 'node:test';
import type * as vscode from 'vscode';
import * as assert from 'node:assert';
import { settle, startHarness, waitFor } from './support/harness';
import type { Harness } from './support/harness';
import { publishedContext } from './support/fake-vscode';
import type { FakeTreeItem } from './support/fake-vscode';
import {
  CAPACITY_VIEW_ID,
  CLEAR_CREDENTIAL_COMMAND_ID,
  CONFIG_SECTION,
  CONTROLLER_URL_SETTING,
  CREDENTIAL_STATE_CONTEXT_KEY,
  ENTER_CREDENTIAL_COMMAND_ID,
  ENVIRONMENTS_VIEW_ID,
} from '../lib/views';
import { CREDENTIAL_SECRET_KEY } from '../lib/credential';
import type { Environment } from '../contracts/contracts';

// A fabricated credential, and the sentinel the "never echoed" assertions look for.
const CREDENTIAL = 'fixture-client-credential';

// The manifest contributes both views; a view no provider registers against renders a loading
// spinner that never resolves, so activation has to register both — under the ids the manifest
// names, which test/manifest.test.ts pins against these same constants.
test('activation registers a provider for both contributed views', async () => {
  const harness = await startHarness();
  try {
    assert.deepStrictEqual(
      harness.host.treeViews.map((view) => view.viewId),
      [ENVIRONMENTS_VIEW_ID, CAPACITY_VIEW_ID]
    );
    for (const view of harness.host.treeViews) {
      assert.deepStrictEqual(view.options.treeDataProvider.getChildren(), []);
    }
  } finally {
    await harness.close();
  }
});

// Both palette commands answer under the ids the manifest contributes: a contributed command with
// no registration behind it fails at the press, and the manifest test pins the other half.
test('activation registers both contributed commands', async () => {
  const harness = await startHarness();
  try {
    assert.deepStrictEqual(
      harness.host.commands.map((entry) => entry.id),
      [ENTER_CREDENTIAL_COMMAND_ID, CLEAR_CREDENTIAL_COMMAND_ID]
    );
  } finally {
    await harness.close();
  }
});

// Every registration is the host's to dispose: activation pushes each into `subscriptions` rather
// than holding it at module scope, so an unloaded extension leaves no view, no command and no
// status-bar item behind.
test('every registration is disposed with the extension context', async () => {
  const harness = await startHarness();
  try {
    await harness.close();

    assert.deepStrictEqual(
      harness.host.treeViews.map((view) => view.disposals),
      [1, 1]
    );
    assert.deepStrictEqual(
      harness.host.commands.map((entry) => entry.disposals),
      [1, 1]
    );
    assert.deepStrictEqual(
      harness.host.statusBarItems.map((item) => item.disposals),
      [1]
    );
  } finally {
    await harness.close();
  }
});

// R12: before a credential exists the panel is in its first-run state. The context key is what
// reveals the manifest's welcome contents, and it is published from activation — a key never
// published leaves the view empty with nothing to say.
test('a machine holding no credential lands in the first-run state', async () => {
  const harness = await startHarness();
  try {
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
  } finally {
    await harness.close();
  }
});

test('a machine holding a credential comes up ready', async () => {
  const harness = await startHarness({ secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL } });
  try {
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
  } finally {
    await harness.close();
  }
});

// The manual way in (R33/R35's fallback): what is typed is stored — trimmed — and the credential
// is then put to the controller as a bearer.
test('entering a credential stores it and reaches the controller with it', async () => {
  const harness = await startHarness({ inputBoxAnswers: ['  ' + CREDENTIAL + '\n'] });
  try {
    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);

    assert.strictEqual(harness.host.secrets.get(CREDENTIAL_SECRET_KEY), CREDENTIAL);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
    // The credential entered is what the window then holds the fleet with: the stream is dialled
    // and the fleet read, both bearing it.
    await waitFor(
      () => harness.controller.requests.some((seen) => seen.url === '/environments'),
      'the fleet to be read'
    );
    assert.strictEqual(harness.controller.stream.connections, 1);
    for (const seen of harness.controller.requests) {
      assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
    }
    assert.deepStrictEqual(harness.host.warnings, []);
  } finally {
    await harness.close();
  }
});

// The credential is asked for as a secret: masked as it is typed, and left standing when the
// window loses focus, since it is being pasted out of somewhere else.
test('the credential is asked for in a masked box that survives a focus change', async () => {
  const harness = await startHarness({ inputBoxAnswers: [CREDENTIAL] });
  try {
    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);

    assert.strictEqual(harness.host.inputBoxes.length, 1);
    assert.strictEqual(harness.host.inputBoxes[0].password, true);
    assert.strictEqual(harness.host.inputBoxes[0].ignoreFocusOut, true);
  } finally {
    await harness.close();
  }
});

// A dismissed box and an empty one are the same answer, and neither is a credential: nothing is
// stored, nothing is called and the panel stays where it was.
test('a dismissed or blank entry changes nothing', async () => {
  const harness = await startHarness({ inputBoxAnswers: [undefined, '   '] });
  try {
    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);
    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);

    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
    assert.deepStrictEqual(harness.controller.requests, []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
  } finally {
    await harness.close();
  }
});

// A refused credential is a STATE, not a toast: the panel returns to its first-run surface saying
// the controller refused it, and nothing pops up. The credential is left in storage — clearing it
// is the operator's call, and the way back is the same box.
test('a controller that refuses the credential returns the panel to first run', async () => {
  const harness = await startHarness({
    inputBoxAnswers: [CREDENTIAL],
    controller: {
      status: 401,
      body: { type: 'unauthenticated', title: 'Unauthenticated', status: 401 },
    },
  });
  try {
    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);

    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'refused');
    assert.strictEqual(harness.host.secrets.get(CREDENTIAL_SECRET_KEY), CREDENTIAL);
    assert.deepStrictEqual(harness.host.warnings, []);
  } finally {
    await harness.close();
  }
});

// The controller answering at all is what judges the credential. A transport failure judges
// nothing, so the panel stays ready — and the operator, who pressed this, is told why their own
// action did not land. The message names the cause and never the credential.
test('an unreachable controller is reported to the operator and refuses nothing', async () => {
  const harness = await startHarness({
    inputBoxAnswers: [CREDENTIAL],
    // Port 1 is reserved and nothing listens on it: the connection is refused, not timed out.
    settings: { [CONFIG_SECTION + '.' + CONTROLLER_URL_SETTING]: 'http://127.0.0.1:1' },
  });
  try {
    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);

    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
    assert.strictEqual(harness.host.warnings.length, 1);
    assert.ok(harness.host.warnings[0].includes('ECONNREFUSED'), harness.host.warnings[0]);
    assert.ok(!harness.host.warnings[0].includes(CREDENTIAL), 'the credential was echoed');
  } finally {
    await harness.close();
  }
});

// Clearing drops the credential and returns the panel to its first-run state. What is dropped is
// gone — a minted credential is displayable once — so this removes the entry rather than
// remembering an empty one.
test('clearing the credential returns the panel to its first-run state', async () => {
  const harness = await startHarness({ secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL } });
  try {
    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);

    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
  } finally {
    await harness.close();
  }
});

// Activation's SecretStorage read is asynchronous and both palette commands are registered before
// it lands, so a command can run and finish inside that window — a locked keychain, which blocks
// the first read on an unlock prompt, is what makes the window long. What the operator did in it
// is the newer fact, and the landing read must not overwrite it.
test('a credential entered while activation is still reading storage is the one that stands', async () => {
  const harness = await startHarness({ holdSecretRead: true, inputBoxAnswers: [CREDENTIAL] });
  try {
    const entering = harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);
    harness.host.releaseSecretRead();
    await entering;
    await settle();

    assert.strictEqual(harness.host.secrets.get(CREDENTIAL_SECRET_KEY), CREDENTIAL);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
  } finally {
    await harness.close();
  }
});

// The other face: a credential cleared inside that window stays cleared. The read carries what
// storage held when it was issued, so a landing read is the way the dropped credential comes back
// — on the wire as well as on the panel.
test('a credential cleared while activation is still reading storage stays cleared', async () => {
  const harness = await startHarness({
    holdSecretRead: true,
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
  });
  try {
    const clearing = harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);
    harness.host.releaseSecretRead();
    await clearing;
    await settle();

    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
  } finally {
    await harness.close();
  }
});

// An environment as the controller surfaces one. These tests are about the wiring, but every row
// they read goes through `getTreeItem`, which renders the whole card off the snapshot — so the
// fixture states every required field and each test overrides only what it is about.
function snapshot(envId: string, overrides: Partial<Environment> = {}): Environment {
  return {
    envId,
    repo: 'pvginkel/KubeCoder',
    profile: 'default',
    status: 'stopped',
    mode: 'normal',
    setupRunning: false,
    capabilities: {
      claudeCode: {},
      codeTunnel: { enabled: false },
      github: { level: 'rw' },
      samba: { enabled: false },
      sshd: { enabled: false },
    },
    endpoints: { dnsName: envId + '.home' },
    memoryLimit: '8Gi',
    storage: { envFolder: '/envs/' + envId },
    createdAt: '2026-08-01T09:00:00Z',
    updatedAt: '2026-08-01T09:00:00Z',
    ...overrides,
  };
}

// The fleet the controller lists, in the order it happens to list it.
const FLEET = {
  items: [snapshot('env-b', { name: 'bravo' }), snapshot('env-a', { name: 'alpha' })],
};

// The environment view's provider, as the host holds it.
function provider(harness: Harness): vscode.TreeDataProvider<unknown> {
  return harness.host.treeViews[0].options.treeDataProvider;
}

// The rows the view is holding, read the way VS Code reads them.
function rows(harness: Harness): unknown[] {
  const children = provider(harness).getChildren();
  return Array.isArray(children) ? children : [];
}

// The rendered rows. `getTreeItem` is declared as returning the real `vscode.TreeItem`, and the
// recorder's stand-in is a subset of it that is not assignable — so the cast is what the seam
// costs, and it is taken once, here.
async function items(harness: Harness): Promise<FakeTreeItem[]> {
  const rendered = await Promise.all(
    rows(harness).map((row) => provider(harness).getTreeItem(row))
  );
  return rendered as unknown as FakeTreeItem[];
}

async function labels(harness: Harness): Promise<unknown[]> {
  return (await items(harness)).map((item) => item.label);
}

function rowsSettle(harness: Harness, count: number): Promise<void> {
  return waitFor(() => rows(harness).length === count, count + ' rows');
}

// Polls the rendered labels until they are the ones expected, and asserts them on the way out so a
// view that never gets there fails on the difference rather than on a timeout.
async function labelsSettle(harness: Harness, expected: unknown[]): Promise<void> {
  const deadline = Date.now() + 2000;
  for (;;) {
    const seen = await labels(harness);
    if (seen.length === expected.length && seen.every((label, at) => label === expected[at])) {
      return;
    }
    if (Date.now() > deadline) {
      assert.deepStrictEqual(seen, expected);
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

// R6, on the wire: the window subscribes FIRST and fetches second. The stream opens carrying no
// snapshot, so the fetch is what populates the panel — and issuing it only once the connection is
// up is what keeps a change landing between the two from being lost.
test('a window holding a credential subscribes, then fetches', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: FLEET },
  });
  try {
    await rowsSettle(harness, 2);

    assert.deepStrictEqual(
      harness.controller.requests.map((seen) => seen.url),
      ['/stream', '/environments']
    );
    assert.strictEqual(harness.controller.requests[0].accept, 'text/event-stream');
    // The view lists by label, whatever order the fetch happened to arrive in.
    assert.deepStrictEqual(await labels(harness), ['alpha', 'bravo']);
  } finally {
    await harness.close();
  }
});

// A `state` frame is a whole replacement for one environment, and a `gone` frame is a removal.
// Both re-render the view from what the store then holds — there is no edit tracking.
test('state and gone frames move the fleet', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: FLEET },
  });
  try {
    await rowsSettle(harness, 2);

    harness.controller.stream.push('state', snapshot('env-a', { name: 'renamed' }));
    await labelsSettle(harness, ['bravo', 'renamed']);

    harness.controller.stream.push('state', snapshot('env-c', { name: 'charlie' }));
    await labelsSettle(harness, ['bravo', 'charlie', 'renamed']);

    harness.controller.stream.push('gone', { envId: 'env-b' });
    await labelsSettle(harness, ['charlie', 'renamed']);
  } finally {
    await harness.close();
  }
});

// The view is re-rendered from state: every fold into the fleet fires the change event the host
// re-reads the rows on.
test('every change re-renders the view', async () => {
  const harness = await startHarness({ secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL } });
  try {
    const changed = provider(harness).onDidChangeTreeData;
    assert.ok(changed);
    let renders = 0;
    changed(() => {
      renders += 1;
    });

    harness.controller.stream.push('state', snapshot('env-a', { name: 'alpha' }));
    await rowsSettle(harness, 1);
    assert.ok(renders >= 1, 'the frame did not re-render the view');

    harness.controller.stream.push('gone', { envId: 'env-a' });
    await rowsSettle(harness, 0);
    assert.ok(renders >= 2, 'the departure did not re-render the view');
  } finally {
    await harness.close();
  }
});

// R8: the item carries a spinner and a word while the window is connecting, and gets out of the
// way once the fleet is up. Its visibility is read as a history — by the time a test looks, the
// connection it is asserting about has already been made.
test('the status bar carries a spinner while connecting and goes away once connected', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: FLEET },
  });
  try {
    await rowsSettle(harness, 2);

    assert.strictEqual(harness.host.statusBarItems.length, 1);
    const item = harness.host.statusBarItems[0];
    assert.ok(item.text.includes('$(sync~spin)'), item.text);
    assert.ok(item.text.includes('Connecting'), item.text);
    assert.deepStrictEqual(item.visibility, [true, false]);
  } finally {
    await harness.close();
  }
});

// R31: nothing the controller pushes about an agent or a parked enrollment reaches the operator —
// no toast, no row, no output line. The state frame behind them is the fence: it proves the two
// were delivered and stepped over rather than merely late.
test('notification and enrollment frames raise nothing', async () => {
  const harness = await startHarness({ secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL } });
  try {
    await waitFor(
      () => harness.controller.requests.length === 2,
      'the window to subscribe and fetch'
    );

    harness.controller.stream.push('notification', {
      envId: 'env-a',
      message: 'the agent is asking',
    });
    harness.controller.stream.push('enrollment', {
      requestId: 'secret-request-id',
      name: 'laptop',
      verificationCode: '123456',
    });
    harness.controller.stream.push('state', snapshot('env-a', { name: 'alpha' }));
    await rowsSettle(harness, 1);

    assert.deepStrictEqual(harness.host.warnings, []);
    assert.deepStrictEqual(await labels(harness), ['alpha']);
  } finally {
    await harness.close();
  }
});

// A dropped stream is reopened and re-seeded: the reconnect's own fetch is what reconciles
// whatever moved while the window was away, since nothing is replayed.
test('a dropped stream is reopened and the fleet re-read', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: FLEET },
  });
  try {
    await rowsSettle(harness, 2);

    harness.controller.answer = {
      status: 200,
      body: { items: [snapshot('env-c', { name: 'charlie' })] },
    };
    harness.controller.stream.drop();

    await waitFor(() => harness.controller.stream.connections === 2, 'the stream to be reopened');
    await rowsSettle(harness, 1);
    assert.deepStrictEqual(await labels(harness), ['charlie']);
    // The indicator says so for the whole of it.
    assert.deepStrictEqual(harness.host.statusBarItems[0].visibility, [true, false, true, false]);
  } finally {
    await harness.close();
  }
});

// The tree holds rows only while the credential is one the controller accepts: VS Code renders a
// view's welcome contents only while it has NO children, so a tree still holding the last fleet it
// saw would hide the surface that says the credential was refused.
test('a refused credential empties the tree and ends the subscription', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: FLEET },
    inputBoxAnswers: ['a-newer-credential'],
  });
  try {
    await rowsSettle(harness, 2);

    harness.controller.answer = {
      status: 401,
      body: { type: 'unauthenticated', title: 'Unauthenticated', status: 401 },
    };
    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);

    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'refused');
    assert.deepStrictEqual(rows(harness), []);

    // The subscription goes with it: a credential the controller has turned down holds nothing
    // open, and the session does not re-dial against it.
    await waitFor(() => harness.controller.stream.holding() === 0, 'the subscription to end');
  } finally {
    await harness.close();
  }
});

// The same on the way out: clearing the credential returns the panel to its first-run state, which
// means the rows go with it.
test('clearing the credential empties the tree', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: FLEET },
  });
  try {
    await rowsSettle(harness, 2);
    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);

    assert.deepStrictEqual(rows(harness), []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
    assert.strictEqual(harness.host.statusBarItems[0].visibility.at(-1), false);
    await waitFor(() => harness.controller.stream.holding() === 0, 'the subscription to end');
  } finally {
    await harness.close();
  }
});

// A machine that holds no credential reaches nothing at all: the first-run surface is what it
// shows, and there is no dial behind it.
test('a machine holding no credential dials nothing', async () => {
  const harness = await startHarness();
  try {
    await settle();

    assert.deepStrictEqual(harness.controller.requests, []);
    assert.strictEqual(harness.controller.stream.connections, 0);
    assert.deepStrictEqual(harness.host.statusBarItems[0].visibility, []);
  } finally {
    await harness.close();
  }
});

// What a row hands the host beyond its label: the icon it is tinted with, the hover the card is
// rendered into, the resource a decoration will hang off (R15) and the id that makes the row the
// same row across a re-render. What any of it PAINTS is host behaviour and is not reachable from
// here (R44).
test('a row carries its icon, its hover and its resource identity', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: { items: [snapshot('env-a', { name: 'alpha' })] } },
  });
  try {
    await rowsSettle(harness, 1);
    const [row] = await items(harness);

    assert.strictEqual(row.label, 'alpha');
    assert.strictEqual(row.id, 'env-a');
    // R13: the icon and the hover carry the state, and the row says nothing else.
    assert.strictEqual(row.description, undefined);
    assert.strictEqual(row.iconPath?.id, 'vm-outline');
    assert.strictEqual(row.iconPath?.color?.id, 'disabledForeground');
    assert.strictEqual(row.resourceUri?.toString(), 'kubecoder-env:/env-a');
    assert.match(row.tooltip?.value ?? '', /^\*\*Stopped\*\*/);
  } finally {
    await harness.close();
  }
});

// The row's identity is the env-id, so a fleet that is merely moving does not reset the host's
// selection under the operator: a `state` frame replaces the element object outright.
test('a row keeps its identity across a state frame', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: { items: [snapshot('env-a', { name: 'alpha' })] } },
  });
  try {
    await rowsSettle(harness, 1);
    harness.controller.stream.push('state', snapshot('env-a', { name: 'alpha', status: 'error' }));
    // The label is unchanged by the frame, so the row count and the labels both settle before it
    // lands — the status the row carries is what says the replacement has been folded in.
    await waitFor(
      () => (rows(harness)[0] as Environment).status === 'error',
      'the state frame to be folded in'
    );

    const [row] = await items(harness);
    assert.strictEqual(row.id, 'env-a');
    assert.strictEqual(row.iconPath?.id, 'error');
  } finally {
    await harness.close();
  }
});

// `supportThemeIcons` turns every `$(name)` in a hover's value into a glyph, and the value is
// built out of wire text — a setup command's `$(date)` would reach the operator as `echo ` and a
// calendar. Nothing in the card needs the flag, so the string does not carry it.
test('the hover is not icon-bearing, so a command off the wire stays text', async () => {
  const broken = snapshot('env-a', {
    name: 'alpha',
    setup: {
      overall: 'failed',
      steps: [{ name: 'deps', command: 'echo $(date)', status: 'running' }],
    },
  });
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: { items: [broken] } },
  });
  try {
    await rowsSettle(harness, 1);
    const [row] = await items(harness);

    assert.strictEqual(row.tooltip?.supportThemeIcons, undefined);
    assert.ok(row.tooltip?.value.includes('Setup running: `echo $(date)`'), row.tooltip?.value);
  } finally {
    await harness.close();
  }
});

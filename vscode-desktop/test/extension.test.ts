import { test } from 'node:test';
import * as assert from 'node:assert';
import { settle, startHarness } from './support/harness';
import { publishedContext } from './support/fake-vscode';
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
// than holding it at module scope, so an unloaded extension leaves no view and no command behind.
test('every registration is disposed with the extension context', async () => {
  const harness = await startHarness();
  try {
    assert.strictEqual(
      harness.context.subscriptions.length,
      harness.host.treeViews.length + harness.host.commands.length
    );

    await harness.close();

    assert.deepStrictEqual(
      harness.host.treeViews.map((view) => view.disposals),
      [1, 1]
    );
    assert.deepStrictEqual(
      harness.host.commands.map((entry) => entry.disposals),
      [1, 1]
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
    assert.deepStrictEqual(
      harness.controller.requests.map((seen) => seen.url),
      ['/environments']
    );
    assert.strictEqual(harness.controller.requests[0].authorization, 'Bearer ' + CREDENTIAL);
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

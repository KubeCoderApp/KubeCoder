import { test } from 'node:test';
import type * as vscode from 'vscode';
import * as assert from 'node:assert';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { settle, startHarness, waitFor } from './support/harness';
import type { FakeAnswer, FakeRoute, Harness, HarnessOptions } from './support/harness';
import { decorationFor, markdownTooltip, publishedContext } from './support/fake-vscode';
import type {
  FakeTreeItem,
  FakeUri,
  RecordedQuickPick,
  RecordedTreeView,
} from './support/fake-vscode';
import {
  CAPACITY_VIEW_ID,
  ATTACH_SESSION_COMMAND_ID,
  CLEAR_CREDENTIAL_COMMAND_ID,
  CONFIG_SECTION,
  CONTROLLER_URL_SETTING,
  CREATE_ENVIRONMENT_COMMAND_ID,
  CREATE_SESSION_COMMAND_ID,
  CREDENTIAL_STATE_CONTEXT_KEY,
  DELETE_ENVIRONMENT_COMMAND_ID,
  DELETE_TIMER_COMMAND_ID,
  ENROLL_MACHINE_COMMAND_ID,
  ENTER_CREDENTIAL_COMMAND_ID,
  ENVIRONMENTS_VIEW_ID,
  ENVIRONMENT_ROW_CONTEXT,
  HIDDEN_ENVIRONMENTS_CONTEXT_KEY,
  HIDDEN_LIST_CONTEXT_KEY,
  IN_POD_OPEN_SESSION_PANEL_COMMAND_ID,
  KILL_ENVIRONMENT_COMMAND_ID,
  OPEN_ENVIRONMENT_COMMAND_ID,
  OPEN_ENVIRONMENT_FILES_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
  OPEN_HELP_COMMAND_ID,
  PROBE_SHARE_BEFORE_OPEN_SETTING,
  RENAME_ENVIRONMENT_COMMAND_ID,
  RESET_ENVIRONMENT_COMMAND_ID,
  RESTART_ENVIRONMENT_COMMAND_ID,
  RETRY_ENVIRONMENT_COMMAND_ID,
  RUN_TIMER_COMMAND_ID,
  SESSION_ROW_CONTEXT,
  SHOW_DEFAULT_LIST_COMMAND_ID,
  SHOW_HIDDEN_LIST_COMMAND_ID,
  START_ENVIRONMENT_COMMAND_ID,
  STOP_ENVIRONMENT_COMMAND_ID,
  STOP_SESSION_COMMAND_ID,
  TIMERS_VIEW_ID,
  TIMER_ROW_CONTEXT,
} from '../lib/views';
import { CAPACITY_MIN_READ_GAP_MS, CAPACITY_TICK_MS } from '../lib/capacity';
import { CREDENTIAL_SECRET_KEY } from '../lib/credential';
import {
  CREATE_SESSION_TOKEN,
  SHARE_PROBE_CEILING_MS,
  SHARE_PROBE_NOTICE_MS,
  SSH_OPEN_NEW_TOKEN,
  SSH_OPEN_TOKEN,
  TUNNEL_OPEN_NEW_TOKEN,
  TUNNEL_OPEN_TOKEN,
} from '../lib/env-actions';
import {
  SESSION_ATTACH_TOKEN,
  SESSION_ROW_SCHEME,
  SESSION_STOP_TOKEN,
} from '../lib/sessions';
import { ENV_ROW_SCHEME } from '../lib/env-row';
import {
  RELOAD_ACTION,
  updateInstalledMessage,
  vsixFileName,
} from '../lib/update';
import { TIMERS_DAY_CHECK_MS } from '../lib/timers';
import type { Environment, Timer } from '../contracts/contracts';

// A fabricated credential, and the sentinel the "never echoed" assertions look for.
const CREDENTIAL = 'fixture-client-credential';

// The manifest contributes three views; a view no provider registers against renders a loading
// spinner that never resolves, so activation has to register all three — under the ids the
// manifest names, which test/manifest.test.ts pins against these same constants.
test('activation registers a provider for every contributed view', async () => {
  const harness = await startHarness();
  try {
    assert.deepStrictEqual(
      harness.host.treeViews.map((view) => view.viewId),
      [ENVIRONMENTS_VIEW_ID, TIMERS_VIEW_ID, CAPACITY_VIEW_ID]
    );
    for (const view of harness.host.treeViews) {
      assert.deepStrictEqual(view.options.treeDataProvider.getChildren(), []);
    }
  } finally {
    await harness.close();
  }
});

// Every contributed command answers under the id the manifest contributes: a contributed command
// with no registration behind it fails at the press, and the manifest test pins the other half.
test('activation registers every contributed command', async () => {
  const harness = await startHarness();
  try {
    assert.deepStrictEqual(
      harness.host.commands.map((entry) => entry.id),
      [
        CREATE_ENVIRONMENT_COMMAND_ID,
        OPEN_HELP_COMMAND_ID,
        SHOW_HIDDEN_LIST_COMMAND_ID,
        SHOW_DEFAULT_LIST_COMMAND_ID,
        OPEN_ENVIRONMENT_COMMAND_ID,
        ENROLL_MACHINE_COMMAND_ID,
        ENTER_CREDENTIAL_COMMAND_ID,
        CLEAR_CREDENTIAL_COMMAND_ID,
        OPEN_ENVIRONMENT_SSH_COMMAND_ID,
        OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
        OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
        OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
        START_ENVIRONMENT_COMMAND_ID,
        RETRY_ENVIRONMENT_COMMAND_ID,
        STOP_ENVIRONMENT_COMMAND_ID,
        KILL_ENVIRONMENT_COMMAND_ID,
        OPEN_ENVIRONMENT_FILES_COMMAND_ID,
        RESTART_ENVIRONMENT_COMMAND_ID,
        RESET_ENVIRONMENT_COMMAND_ID,
        DELETE_ENVIRONMENT_COMMAND_ID,
        RENAME_ENVIRONMENT_COMMAND_ID,
        CREATE_SESSION_COMMAND_ID,
        ATTACH_SESSION_COMMAND_ID,
        STOP_SESSION_COMMAND_ID,
        RUN_TIMER_COMMAND_ID,
        DELETE_TIMER_COMMAND_ID,
      ]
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
      [1, 1, 1]
    );
    assert.deepStrictEqual(
      harness.host.commands.map((entry) => entry.disposals),
      harness.host.commands.map(() => 1)
    );
    assert.strictEqual(harness.host.commands.length, 26);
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
    const reported = harness.host.warnings[0].message;
    assert.ok(reported.includes('ECONNREFUSED'), reported);
    assert.ok(!reported.includes(CREDENTIAL), 'the credential was echoed');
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
    // The move to first run IS the report here, so nothing pops up over it. The words belong to
    // the window whose read failed, which never said what it held.
    assert.deepStrictEqual(harness.host.messages, []);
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

// V01: the welcome contents are gated on a context key, and a view whose key was never published
// renders none of them — a blank panel with no way in. Activation writes `none` ahead of
// everything, so the window a slow or locked keychain leaves open shows the first-run surface
// while the read is still out.
test('the credential state is published before activation waits on the keychain', async () => {
  const harness = await startHarness({
    holdSecretRead: true,
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
  });
  try {
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
    // Ahead of everything: the first thing the window did, with the views and the commands
    // registered after it.
    assert.strictEqual(harness.host.executions[0].command, 'setContext');
    assert.strictEqual(harness.host.executions[0].args[0], CREDENTIAL_STATE_CONTEXT_KEY);
    assert.ok(harness.host.treeViews.length > 0, 'no view was registered');
    assert.ok(harness.host.commands.length > 0, 'no command was registered');

    // And the read that lands replaces it with what storage actually holds.
    harness.host.releaseSecretRead();
    await waitFor(
      () => publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY) === 'ready',
      'the stored credential to publish ready'
    );
  } finally {
    await harness.close();
  }
});

// V02: a keychain that rejects the read leaves the window unable to say what this machine holds,
// and nothing re-reads storage — so it is unable for as long as the window is open. That is a
// state with a welcome of its own rather than a key nothing ever published.
test('a secret storage read that fails lands in a state the panel can render', async () => {
  const harness = await startHarness({ secretErrors: { get: 'the keychain is locked' } });
  try {
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'unreadable');
    // Nothing pressed it, so nothing is raised over it: the welcome contents are the report.
    assert.deepStrictEqual(harness.host.errors, []);
    assert.deepStrictEqual(harness.host.warnings, []);
  } finally {
    await harness.close();
  }
});

// V03: the window recovers in place. What the operator pastes is written and the panel goes live
// off it — the failed read is left behind rather than swallowing the paste.
test('a credential entered after a failed read is stored and takes the panel live', async () => {
  const harness = await startHarness({
    secretErrors: { get: 'the keychain is locked' },
    inputBoxAnswers: [CREDENTIAL],
  });
  try {
    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);

    assert.strictEqual(harness.host.secrets.get(CREDENTIAL_SECRET_KEY), CREDENTIAL);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
  } finally {
    await harness.close();
  }
});

// V03/V04: clearing is the only way out of a bad stored credential short of a reload, so it stays
// offered where the read failed. The move to first-run reports nothing there — nothing ever said
// what was held — so the press is answered in words.
test('clearing after a failed read drops the entry and says so', async () => {
  const harness = await startHarness({
    secretErrors: { get: 'the keychain is locked' },
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
  });
  try {
    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);

    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
    assert.strictEqual(harness.host.messages.length, 1);
    assert.match(harness.host.messages[0].message, /cleared/);
  } finally {
    await harness.close();
  }
});

// The other end of the same keychain: one that refuses the delete. The press is answered with the
// cause, and the panel goes on saying what it said, because nothing was dropped.
test('a clear the keychain refuses is reported rather than silently lost', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    secretErrors: { delete: 'the keychain is locked' },
  });
  try {
    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);

    assert.strictEqual(harness.host.errors.length, 1);
    assert.match(harness.host.errors[0], /the keychain is locked/);
    assert.strictEqual(harness.host.secrets.get(CREDENTIAL_SECRET_KEY), CREDENTIAL);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
  } finally {
    await harness.close();
  }
});

// A paste the keychain refuses to store reached nothing, so it is reported and the window does not
// go on to read the fleet with a credential it never wrote.
test('a credential the keychain refuses to store is reported and changes nothing', async () => {
  const harness = await startHarness({
    inputBoxAnswers: [CREDENTIAL],
    secretErrors: { store: 'the keychain is locked' },
  });
  try {
    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);

    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
    assert.strictEqual(harness.host.errors.length, 1);
    assert.match(harness.host.errors[0], /the keychain is locked/);
    assert.deepStrictEqual(harness.host.warnings, []);
  } finally {
    await harness.close();
  }
});

// V06: a press that lands inside the read's window waits on it, and a locked keychain makes that
// window as long as its unlock prompt sits. The wait is shown, so the operator sees a window
// working rather than a press that did nothing at all.
test('a credential verb pressed before the keychain answers shows the wait', async () => {
  const harness = await startHarness({ holdSecretRead: true, inputBoxAnswers: [CREDENTIAL] });
  try {
    const entering = harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);
    await settle();

    assert.strictEqual(harness.host.progresses.length, 1);
    assert.match(harness.host.progresses[0].title || '', /keychain/);

    harness.host.releaseSecretRead();
    await entering;
    assert.strictEqual(harness.host.secrets.get(CREDENTIAL_SECRET_KEY), CREDENTIAL);
  } finally {
    await harness.close();
  }
});

// And the common case raises nothing: a read that has already answered is not a wait to report.
test('a credential verb pressed after the keychain answered shows no wait', async () => {
  const harness = await startHarness({ secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL } });
  try {
    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);

    assert.deepStrictEqual(harness.host.progresses, []);
  } finally {
    await harness.close();
  }
});

// The enrollment flow's fixtures (R35). The request id is what the poll route is keyed by, so
// the ticket and the route below name the same one.
// The credential a window is already holding where the flow's job is to REPLACE it.
const STALE_CREDENTIAL = 'fixture-refused-credential';

const REQUEST_ID = 'Zm9vYmFyYmF6cXV4MTIzNDU2';
const VERIFICATION_CODE = '418306';
const PARK_ROUTE = 'POST /clients/enrollments';
const POLL_ROUTE = 'GET /clients/enrollments/' + REQUEST_ID;

const TICKET: FakeAnswer = {
  status: 200,
  body: { requestId: REQUEST_ID, verificationCode: VERIFICATION_CODE, name: 'macbook' },
};

function enrollmentPoll(state: string, credential?: string): FakeRoute {
  return {
    status: 200,
    body: { state, name: state === 'gone' ? null : 'macbook', credential: credential || null },
  };
}

// The whole of R35: from the first-run state the operator enrolls this machine and ends up
// connected, in this window, with nothing pasted and nothing restarted. The credential the
// approval minted is in SecretStorage and is what the fleet is then read with.
test('an approved enrollment stores the credential and brings the panel up live', async () => {
  const harness = await startHarness({
    inputBoxAnswers: ['macbook'],
    routes: { [PARK_ROUTE]: TICKET, [POLL_ROUTE]: enrollmentPoll('approved', CREDENTIAL) },
  });
  try {
    await harness.invoke(ENROLL_MACHINE_COMMAND_ID);

    assert.strictEqual(harness.host.secrets.get(CREDENTIAL_SECRET_KEY), CREDENTIAL);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
    await waitFor(
      () => harness.controller.requests.some((seen) => seen.url === '/environments'),
      'the fleet to be read'
    );
    assert.strictEqual(harness.controller.stream.connections, 1);

    // The two enrollment routes are what a machine holding no credential reaches, so neither
    // carries a bearer — and everything after the approval carries the one it was handed.
    for (const seen of harness.controller.requests) {
      const enrolling = (seen.url || '').startsWith('/clients/enrollments');
      assert.strictEqual(seen.authorization, enrolling ? undefined : 'Bearer ' + CREDENTIAL);
    }
    assert.deepStrictEqual(harness.host.errors, []);
    assert.deepStrictEqual(harness.host.warnings, []);
    // The operator is told which name the credential was issued to: it is the name a later revoke
    // needs, and the controller may have normalised what they typed.
    assert.strictEqual(harness.host.messages.length, 1);
    assert.ok(harness.host.messages[0].message.includes('macbook'), harness.host.messages[0].message);
  } finally {
    await harness.close();
  }
});

// The other end of that same approval: a keychain that refuses the write. A minted credential is
// displayable once, so what the write did not take is gone — and an announcement over it would
// leave the operator holding a machine told it is enrolled, with nothing stored and the flow the
// only way back.
test('an approved enrollment the keychain refuses to store announces nothing', async () => {
  const harness = await startHarness({
    inputBoxAnswers: ['macbook'],
    secretErrors: { store: 'the keychain is locked' },
    routes: { [PARK_ROUTE]: TICKET, [POLL_ROUTE]: enrollmentPoll('approved', CREDENTIAL) },
  });
  try {
    await harness.invoke(ENROLL_MACHINE_COMMAND_ID);

    assert.deepStrictEqual(harness.host.messages, []);
    // What the press is answered with instead is the store's own report, naming the cause.
    assert.strictEqual(harness.host.errors.length, 1);
    assert.match(harness.host.errors[0], /the keychain is locked/);
    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
  } finally {
    await harness.close();
  }
});

// The name is the operator's, asked for in a box that survives a focus change — the flow sends
// them to Telegram — and posted as the request's whole body, trimmed.
test('the machine is enrolled under the name the operator typed', async () => {
  const harness = await startHarness({
    inputBoxAnswers: ['  macbook  '],
    routes: { [PARK_ROUTE]: TICKET, [POLL_ROUTE]: enrollmentPoll('approved', CREDENTIAL) },
  });
  try {
    await harness.invoke(ENROLL_MACHINE_COMMAND_ID);

    const parked = harness.controller.requests.find((seen) => seen.url === '/clients/enrollments');
    assert.strictEqual(parked && parked.method, 'POST');
    assert.strictEqual(parked && parked.body, JSON.stringify({ name: 'macbook' }));
    assert.strictEqual(harness.host.inputBoxes.length, 1);
    assert.strictEqual(harness.host.inputBoxes[0].ignoreFocusOut, true);
  } finally {
    await harness.close();
  }
});

// R8's spinner is the connection's; this is the flow's own wait. The verification code is what
// the operator compares against the Telegram prompt, so it is on screen for as long as the
// request is parked — and the notification is cancellable, since the wait is on a human.
test('the verification code is shown while the request waits to be answered', async () => {
  const harness = await startHarness({
    inputBoxAnswers: ['macbook'],
    routes: { [PARK_ROUTE]: TICKET, [POLL_ROUTE]: enrollmentPoll('pending') },
  });
  try {
    const enrolling = harness.invoke(ENROLL_MACHINE_COMMAND_ID);
    await waitFor(
      () => harness.controller.requests.some((seen) => seen.url === '/clients/enrollments/' + REQUEST_ID),
      'the request to be polled'
    );

    assert.strictEqual(harness.host.progresses.length, 1);
    const notification = harness.host.progresses[0];
    assert.strictEqual(notification.cancellable, true);
    assert.ok(
      notification.messages.some((message) => message.includes(VERIFICATION_CODE)),
      notification.messages.join(' | ')
    );

    // Cancelling ends the wait now rather than at the end of a poll gap, and says nothing: the
    // operator ended it. The parked request stands until its own TTL — there is no route that
    // un-parks one.
    notification.cancel();
    await enrolling;

    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
    assert.deepStrictEqual(harness.host.errors, []);
    assert.deepStrictEqual(harness.host.warnings, []);
    assert.deepStrictEqual(harness.host.messages, []);
  } finally {
    await harness.close();
  }
});

// A denial is the operator saying no, and it is reported as that. Nothing is stored and the panel
// stays in its first-run state, where the same button is the way to ask again.
test('a denied request is reported and stores nothing', async () => {
  const harness = await startHarness({
    inputBoxAnswers: ['macbook'],
    routes: { [PARK_ROUTE]: TICKET, [POLL_ROUTE]: enrollmentPoll('denied') },
  });
  try {
    await harness.invoke(ENROLL_MACHINE_COMMAND_ID);

    assert.strictEqual(harness.host.warnings.length, 1);
    assert.ok(harness.host.warnings[0].message.includes('denied'), harness.host.warnings[0].message);
    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
  } finally {
    await harness.close();
  }
});

// `gone` is expired, already collected, or never held — including an approval that landed in the
// last seconds of the TTL, which the controller does not extend (187's close-out B4). So it is
// START OVER and never a refusal: an operator told they were denied would not press it again.
test('a request that is gone reads as start over, not as a refusal', async () => {
  const harness = await startHarness({
    inputBoxAnswers: ['macbook'],
    routes: { [PARK_ROUTE]: TICKET, [POLL_ROUTE]: enrollmentPoll('gone') },
  });
  try {
    await harness.invoke(ENROLL_MACHINE_COMMAND_ID);

    assert.strictEqual(harness.host.warnings.length, 1);
    const reported = harness.host.warnings[0].message;
    assert.ok(reported.includes('again'), reported);
    assert.ok(!reported.includes('denied'), reported);
    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
  } finally {
    await harness.close();
  }
});

// The name rules are the controller's (D112's neighbour on `POST /clients`), and a full parked set
// is its answer too. Both come back as problems, and the extension relays what the document says
// rather than deciding for itself which names are acceptable.
test('a refused enrollment is relayed with the controller cause', async () => {
  const harness = await startHarness({
    inputBoxAnswers: ['MacBook Pro'],
    routes: {
      [PARK_ROUTE]: {
        status: 422,
        body: {
          type: 'validation-error',
          title: 'Invalid client name',
          status: 422,
          detail: 'name must match [a-z0-9][a-z0-9._-]*',
        },
      },
    },
  });
  try {
    await harness.invoke(ENROLL_MACHINE_COMMAND_ID);

    assert.strictEqual(harness.host.errors.length, 1);
    assert.ok(harness.host.errors[0].includes('Invalid client name'), harness.host.errors[0]);
    assert.deepStrictEqual([...harness.host.secrets.keys()], []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
  } finally {
    await harness.close();
  }
});

// A dismissed box and a blank one are the same answer, and neither enrolls anything: no request is
// parked, so nothing reaches the operator's Telegram prompt either.
test('a dismissed or blank name enrolls nothing', async () => {
  const harness = await startHarness({ inputBoxAnswers: [undefined, '   '] });
  try {
    await harness.invoke(ENROLL_MACHINE_COMMAND_ID);
    await harness.invoke(ENROLL_MACHINE_COMMAND_ID);

    assert.deepStrictEqual(harness.controller.requests, []);
    assert.deepStrictEqual(harness.host.progresses, []);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'none');
  } finally {
    await harness.close();
  }
});

// Enrolling is offered in EVERY credential state (lib/views.ts), so `refused` is one of the states
// the button has to rescue — and getting there is more than the store: the panel renders off the
// published state, and one left at `refused` keeps the first-run surface up over a credential that
// works, with no stream and no rows, until the window is reloaded.
test('enrolling a machine whose credential was refused brings the panel back live', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: STALE_CREDENTIAL },
    inputBoxAnswers: ['macbook'],
    // What the window starts holding is a credential the controller turns down, so activation's
    // own fetch is what puts the panel in its refused state.
    controller: {
      status: 401,
      body: { type: 'unauthenticated', title: 'Unauthenticated', status: 401 },
    },
    routes: { [PARK_ROUTE]: TICKET, [POLL_ROUTE]: enrollmentPoll('approved', CREDENTIAL) },
  });
  try {
    await waitFor(
      () => publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY) === 'refused',
      'the held credential to be refused'
    );
    // The one the approval mints is a credential the controller accepts.
    harness.controller.answer = { status: 200, body: { items: [] } };

    await harness.invoke(ENROLL_MACHINE_COMMAND_ID);

    assert.strictEqual(harness.host.secrets.get(CREDENTIAL_SECRET_KEY), CREDENTIAL);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
    // Live, not merely stored: a second connection is dialled and the fleet is re-read under the
    // credential this machine was just enrolled with.
    await waitFor(
      () =>
        harness.controller.requests.some(
          (seen) => seen.url === '/environments' && seen.authorization === 'Bearer ' + CREDENTIAL
        ),
      'the fleet to be re-read with the enrolled credential'
    );
    assert.strictEqual(harness.controller.stream.connections, 2);
  } finally {
    await harness.close();
  }
});

// An environment as the controller surfaces one. These tests are about the wiring, but every row
// they read goes through `getTreeItem`, which renders the whole card off the snapshot — so the
// fixture states every required field and each test overrides only what it is about. It is
// running and the operator's own, so it is a row of the default list the view opens on; a test
// whose subject is a cleanly stopped environment reaches its row through the hidden list.
function snapshot(envId: string, overrides: Partial<Environment> = {}): Environment {
  return {
    envId,
    repo: 'KubeCoderApp/KubeCoder',
    repos: [
      { url: 'https://github.com/KubeCoderApp/KubeCoder.git', dir: '/work/KubeCoder', shared: false, ref: null },
    ],
    profile: 'default',
    status: 'running',
    mode: 'normal',
    setupRunning: false,
    capabilities: {
      capacityExempt: { enabled: false },
      codeTunnel: { enabled: false },
      editor: { state: 'none', address: null, basePath: '/code/' + envId, opens: null },
      fleetAdmin: { enabled: false },
      github: { level: 'rw' },
      samba: { enabled: false },
      sshd: { enabled: false },
    },
    endpoints: { host: envId + '.home', dnsName: envId + '.home' },
    memoryLimit: '8Gi',
    storage: { envFolder: '/envs/' + envId },
    createdAt: '2026-08-01T09:00:00Z',
    updatedAt: '2026-08-01T09:00:00Z',
    lastEnvActivity: null,
    managedBy: null,
    ...overrides,
  };
}

// The fleet the controller lists, in the order it happens to list it.
const FLEET = {
  items: [snapshot('env-b', { name: 'bravo' }), snapshot('env-a', { name: 'alpha' })],
};

// One contributed view's registration, found by the id it was registered under.
function viewOf(harness: Harness, viewId: string): RecordedTreeView {
  const found = harness.host.treeViews.find((view) => view.viewId === viewId);
  assert.ok(found !== undefined, viewId + ' was not registered');
  return found;
}

// The environment view's provider, as the host holds it.
function provider(harness: Harness): vscode.TreeDataProvider<unknown> {
  return viewOf(harness, ENVIRONMENTS_VIEW_ID).options.treeDataProvider;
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

// Waits for the window's fleet read to land: the render it causes publishes what the default list
// hides, which no render before the seed does. The rows it settles on are the shown list's, which
// need not be every environment the fleet holds.
function seeded(harness: Harness): Promise<void> {
  return waitFor(() => {
    const hidden = publishedContext(harness.host, HIDDEN_ENVIRONMENTS_CONTEXT_KEY);
    return hidden === 'none' || hidden === 'some';
  }, 'the fleet read to land');
}

// The eye in the view's title, pressed: the view swaps to its hidden list (ruling D1). A test whose
// subject is a cleanly stopped environment reaches its row there, as the operator does.
async function showHidden(harness: Harness): Promise<void> {
  await harness.invoke(SHOW_HIDDEN_LIST_COMMAND_ID);
}

// The row the view is holding for one environment. Every fold rebuilds the tree from the store,
// so the element the host would hand back to `getChildren` is re-read rather than remembered.
function environmentRow(harness: Harness, envId: string): unknown {
  const found = rows(harness).find((row) => (row as Environment).envId === envId);
  assert.ok(found !== undefined, envId + ' is not a row');
  return found;
}

// One node's children, read the way VS Code reads them when the operator opens it.
async function childrenOf(harness: Harness, node: unknown): Promise<unknown[]> {
  const children = await provider(harness).getChildren(node);
  return Array.isArray(children) ? children : [];
}

async function childItems(harness: Harness, node: unknown): Promise<FakeTreeItem[]> {
  const children = await childrenOf(harness, node);
  const rendered = await Promise.all(
    children.map((child) => provider(harness).getTreeItem(child))
  );
  return rendered as unknown as FakeTreeItem[];
}

// The session set as the stream pushes it. Nothing fetches a list — the controller sends one
// `sessions` frame per environment on connect and one more whenever a set moves — so a test that
// wants rows under an environment is a test that pushes the frame carrying them.
async function pushSessions(
  harness: Harness,
  envId: string,
  sessions: unknown[]
): Promise<void> {
  harness.controller.stream.push('sessions', { envId, sessions });
  await waitFor(
    () => heldChildren(harness, envId).length === sessions.length,
    'the pushed session set to reach the rows of ' + envId
  );
}

// One environment's children as the tree holds them right now. `getChildren` answers off the
// store, so this is synchronous and can be polled.
function heldChildren(harness: Harness, envId: string): unknown[] {
  const found = rows(harness).find((row) => (row as Environment).envId === envId);
  if (found === undefined) {
    return [];
  }
  const children = provider(harness).getChildren(found);
  return Array.isArray(children) ? children : [];
}

// How many times the window has asked for one path.
function asked(harness: Harness, url: string): number {
  return harness.controller.requests.filter((seen) => seen.url === url).length;
}

// The capacity view's host handle, which its visibility is driven from, and its provider.
function capacityView(harness: Harness): RecordedTreeView {
  return viewOf(harness, CAPACITY_VIEW_ID);
}

function capacityProvider(harness: Harness): vscode.TreeDataProvider<unknown> {
  return capacityView(harness).options.treeDataProvider;
}

async function capacityItems(harness: Harness, node?: unknown): Promise<FakeTreeItem[]> {
  const children = await capacityProvider(harness).getChildren(node);
  const rendered = await Promise.all(
    (Array.isArray(children) ? children : []).map((child) =>
      capacityProvider(harness).getTreeItem(child)
    )
  );
  return rendered as unknown as FakeTreeItem[];
}

const SESSIONS_PATH = '/environments/env-a/sessions';

// A running environment, which is the only status the worker-proxied session route answers for.
const RUNNING = { items: [snapshot('env-a', { name: 'alpha', status: 'running' })] };

const TWO_SESSIONS = {
  sessions: [
    {
      name: 'claude',
      title: 'Reviewing the deploy chart',
      state: 'running',
      mode: 'interactive',
      cwd: '/work/DesignAssistant',
      lastActivityAt: '2026-08-01T09:00:00Z',
      working: false,
    },
    {
      name: 'claude-2',
      title: 'Porting the title algorithm',
      state: 'stopped',
      mode: 'headless',
      cwd: '/home/ubuntu',
      lastActivityAt: '2026-08-01T08:00:00Z',
      working: false,
    },
  ],
};

// A set the worker listed headless-first, so the block the rows draw it in is observable rather
// than inherited from the wire order.
const MIXED_SESSIONS = [
  {
    name: 'agent-1',
    title: 'Sweeping the backlog',
    state: 'running',
    mode: 'headless',
    cwd: '/work/KubeCoder',
    lastActivityAt: '2026-08-01T09:30:00Z',
    working: false,
  },
  TWO_SESSIONS.sessions[0],
  {
    name: 'agent-2',
    title: 'Re-running the gate',
    state: 'stopped',
    mode: 'headless',
    cwd: '/work/KubeCoder',
    lastActivityAt: '2026-08-01T07:30:00Z',
    working: false,
  },
  TWO_SESSIONS.sessions[1],
];

const CAPACITY = {
  node: 'srvk8s4',
  allocatableMemory: '60Gi',
  usedMemory: '21Gi',
  committedMemory: '9Gi',
  runningEnvironments: 1,
  maxEnvironments: 5,
  overflowEnvironments: 0,
  overflowSlots: 0,
  exemptEnvironments: 0,
  environments: [
    { envId: 'env-a', status: 'running', committedMemory: '9Gi', usedMemory: '1200Mi' },
  ],
};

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

    // A frame pushed before the window's stream is open reaches nobody.
    await waitFor(() => harness.controller.stream.holding() === 1, 'the stream to open');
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

// The reconcile reads the answer's `unprojectable` too: an env the controller could not project
// this time is present rather than gone, so the re-seed keeps the row it left standing while the
// env genuinely missing from `items` goes.
test('a re-read that withholds an environment keeps its row', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: FLEET },
  });
  try {
    await rowsSettle(harness, 2);

    harness.controller.answer = {
      status: 200,
      body: { items: [snapshot('env-c', { name: 'charlie' })], unprojectable: ['env-a'] },
    };
    harness.controller.stream.drop();

    await waitFor(() => harness.controller.stream.connections === 2, 'the stream to be reopened');
    await labelsSettle(harness, ['alpha', 'charlie']);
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
    assert.strictEqual(row.iconPath?.id, 'vm-running');
    assert.strictEqual(row.iconPath?.color?.id, 'charts.green');
    assert.strictEqual(row.resourceUri?.toString(), 'kubecoder-env:/env-a');
    assert.match(markdownTooltip(row)?.value ?? '', /^\*\*Running\*\*/);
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

    const tooltip = markdownTooltip(row);
    assert.strictEqual(tooltip?.supportThemeIcons, undefined);
    assert.ok(tooltip?.value.includes('Setup running: `echo $(date)`'), tooltip?.value);
  } finally {
    await harness.close();
  }
});

// ---------------------------------------------------------------------------------------------
// The default and hidden lists, the view's header and the managed mark (ruling D1)
// ---------------------------------------------------------------------------------------------

// Two environments the default list shows by their own state, one cleanly stopped, two cleanly
// managed — one of them stopped, which counts once, as managed — and one managed but in error,
// which is the operator's problem and shown. The labels carry numbers that sort differently as
// plain text, and the hidden list's natural order interleaves its stopped and managed rows.
const SPLIT_FLEET = {
  items: [
    snapshot('env-a', { name: 'KubeCoder-10' }),
    snapshot('env-b', { name: 'KubeCoder-2' }),
    snapshot('env-c', { name: 'KubeCoder-3', status: 'stopped' }),
    snapshot('env-d', { name: 'KubeCoder-1', managedBy: 'pilot' }),
    snapshot('env-e', { name: 'KubeCoder-20', status: 'stopped', managedBy: 'pilot' }),
    snapshot('env-f', { name: 'pilot-1', status: 'error', managedBy: 'pilot' }),
  ],
};

const DEFAULT_LABELS = ['KubeCoder-2', 'KubeCoder-10', 'pilot-1'];
const HIDDEN_LABELS = ['KubeCoder-1', 'KubeCoder-3', 'KubeCoder-20'];

async function splitHarness(): Promise<Harness> {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    routes: { '/environments': { status: 200, body: SPLIT_FLEET } },
  });
  await seeded(harness);
  return harness;
}

function environmentsView(harness: Harness): RecordedTreeView {
  return viewOf(harness, ENVIRONMENTS_VIEW_ID);
}

// Whether the host would draw the environment view's welcome contents: VS Code does only while the
// view has no rows and its message line, which this extension never sets, is empty
// (`shouldShowWelcome`, src/vs/workbench/browser/parts/views/treeView.ts at the `engines` floor).
// Which entry it draws is the manifest's `when` clauses over the published keys.
function welcomeDrawable(harness: Harness): boolean {
  return rows(harness).length === 0;
}

// A row's hover, one entry per rendered line.
function hoverLines(item: FakeTreeItem): string[] {
  return (markdownTooltip(item)?.value ?? '').split('  \n');
}

// V04/V05: the view opens on the default list — what the operator tends — in natural order, under
// the view's own name, its description counting what it leaves out, by kind.
test('the view opens on the default list, in natural order, counting what it hides', async () => {
  const harness = await splitHarness();
  try {
    assert.deepStrictEqual(await labels(harness), DEFAULT_LABELS);
    assert.deepStrictEqual(environmentsView(harness).titles, []);
    assert.strictEqual(environmentsView(harness).description, '1 stopped · 2 managed');
    assert.strictEqual(publishedContext(harness.host, HIDDEN_LIST_CONTEXT_KEY), false);
    assert.strictEqual(publishedContext(harness.host, HIDDEN_ENVIRONMENTS_CONTEXT_KEY), 'some');
  } finally {
    await harness.close();
  }
});

// Ruling D1: the eye swaps the SAME view to the hidden list — one list, natural order, no grouping
// by status, the view's description saying which list it is — and Back swaps it back. The title
// stays the view's own name throughout: the host title-cases it. The context key is
// what swaps the title's two actions, and nothing is persisted: the next window opens on the default list whatever this one showed.
test('the eye swaps the view to the hidden list, and Back swaps it back', async () => {
  const harness = await splitHarness();
  try {
    const renders = renderCount(harness);
    await harness.invoke(SHOW_HIDDEN_LIST_COMMAND_ID);

    assert.deepStrictEqual(await labels(harness), HIDDEN_LABELS);
    assert.strictEqual(environmentsView(harness).description, 'hidden');
    assert.strictEqual(publishedContext(harness.host, HIDDEN_LIST_CONTEXT_KEY), true);
    assert.strictEqual(renders(), 1);
    assert.strictEqual(harness.host.treeViews.length, 3);
    // A row of the hidden list is the row it always was: the env-id its id, no description.
    const rendered = await items(harness);
    assert.deepStrictEqual(
      rendered.map((item) => item.id),
      ['env-d', 'env-c', 'env-e']
    );
    assert.deepStrictEqual(
      rendered.map((item) => item.description),
      [undefined, undefined, undefined]
    );

    await harness.invoke(SHOW_DEFAULT_LIST_COMMAND_ID);

    assert.deepStrictEqual(await labels(harness), DEFAULT_LABELS);
    assert.strictEqual(environmentsView(harness).description, '1 stopped · 2 managed');
    assert.strictEqual(publishedContext(harness.host, HIDDEN_LIST_CONTEXT_KEY), false);
    assert.strictEqual(renders(), 2);
    assert.deepStrictEqual(environmentsView(harness).titles, []);

    await harness.invoke(SHOW_HIDDEN_LIST_COMMAND_ID);
  } finally {
    await harness.close();
  }

  const next = await splitHarness();
  try {
    assert.deepStrictEqual(await labels(next), DEFAULT_LABELS);
    assert.strictEqual(publishedContext(next.host, HIDDEN_LIST_CONTEXT_KEY), false);
  } finally {
    await next.close();
  }
});

// The lists, the counts and the welcome state follow the fleet as the rows always have: an
// environment that stops leaves the default list, one that comes out of error under its manager
// joins the hidden list, and a default list emptied of everything but what it hides reads `some`.
test('the lists and the count follow the fleet', async () => {
  const harness = await splitHarness();
  try {
    harness.controller.stream.push('state', snapshot('env-a', { name: 'KubeCoder-10', status: 'stopped' }));
    await labelsSettle(harness, ['KubeCoder-2', 'pilot-1']);
    assert.strictEqual(environmentsView(harness).description, '2 stopped · 2 managed');

    harness.controller.stream.push('state', snapshot('env-f', { name: 'pilot-1', managedBy: 'pilot' }));
    await labelsSettle(harness, ['KubeCoder-2']);
    assert.strictEqual(environmentsView(harness).description, '2 stopped · 3 managed');

    harness.controller.stream.push('gone', { envId: 'env-b' });
    await labelsSettle(harness, []);
    assert.strictEqual(publishedContext(harness.host, HIDDEN_ENVIRONMENTS_CONTEXT_KEY), 'some');
    assert.ok(welcomeDrawable(harness));

    for (const envId of ['env-a', 'env-c', 'env-d', 'env-e', 'env-f']) {
      harness.controller.stream.push('gone', { envId });
    }
    await waitFor(
      () => publishedContext(harness.host, HIDDEN_ENVIRONMENTS_CONTEXT_KEY) === 'none',
      'the default list to hide nothing'
    );
    assert.strictEqual(environmentsView(harness).description, undefined);
  } finally {
    await harness.close();
  }
});

// V18: the empty default list's welcome is gated on what the window has READ. While the first
// fetch is out nothing is published for it, so no entry claims that nothing is running; the seed
// publishes whether anything is hidden, which picks the entry with or without the eye's button;
// and a credential going takes the claim back with the fleet.
test('the welcome state waits for the fleet read and goes with the credential', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    holdSecretRead: true,
    routes: { '/environments': { status: 200, body: { items: [] } } },
  });
  try {
    harness.controller.hold.add('/environments');
    harness.host.releaseSecretRead();
    await waitFor(() => asked(harness, '/environments') === 1, 'the fleet read to be issued');

    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
    assert.strictEqual(publishedContext(harness.host, HIDDEN_ENVIRONMENTS_CONTEXT_KEY), undefined);

    harness.controller.release();
    await seeded(harness);
    assert.strictEqual(publishedContext(harness.host, HIDDEN_ENVIRONMENTS_CONTEXT_KEY), 'none');
    assert.ok(welcomeDrawable(harness));

    harness.controller.stream.push('state', snapshot('env-a', { name: 'alpha', status: 'stopped' }));
    await waitFor(
      () => publishedContext(harness.host, HIDDEN_ENVIRONMENTS_CONTEXT_KEY) === 'some',
      'the stopped environment to be hidden'
    );
    assert.ok(welcomeDrawable(harness));

    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);
    assert.strictEqual(publishedContext(harness.host, HIDDEN_ENVIRONMENTS_CONTEXT_KEY), 'unloaded');
    assert.strictEqual(environmentsView(harness).description, undefined);
  } finally {
    await harness.close();
  }
});

// An empty hidden list is no first-run surface: the welcome contents are gated on the default list
// being shown, and the hidden list's description still says which list the view is on.
test('an empty hidden list says which list it is', async () => {
  const harness = await fleetHarness([snapshot('env-a', { name: 'alpha' })]);
  try {
    await harness.invoke(SHOW_HIDDEN_LIST_COMMAND_ID);
    assert.deepStrictEqual(rows(harness), []);
    assert.strictEqual(publishedContext(harness.host, HIDDEN_LIST_CONTEXT_KEY), true);
    assert.strictEqual(environmentsView(harness).description, 'hidden');
  } finally {
    await harness.close();
  }
});

// A start of the operator's own environment from the hidden list takes the view back to the default
// list, where that environment goes as it starts. A managed one stays hidden whatever its status,
// so starting it leaves the view where it is, and so does a start the controller refused.
test('a start from the hidden list swaps the view back to the default list', async () => {
  const harness = await fleetHarness([
    snapshot('env-a', { name: 'alpha', status: 'stopped' }),
    snapshot('env-b', { name: 'bravo', status: 'stopped', managedBy: 'pilot' }),
  ]);
  try {
    await showHidden(harness);
    await harness.invoke(START_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-b'));
    assert.strictEqual(publishedContext(harness.host, HIDDEN_LIST_CONTEXT_KEY), true);

    await harness.invoke(START_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));
    assert.strictEqual(publishedContext(harness.host, HIDDEN_LIST_CONTEXT_KEY), false);
    assert.notStrictEqual(environmentsView(harness).description, 'hidden');
    assert.deepStrictEqual(verbCalls(harness), [
      { method: 'POST', url: '/environments/env-b/start', body: undefined },
      { method: 'POST', url: '/environments/env-a/start', body: undefined },
    ]);
  } finally {
    await harness.close();
  }

  const refused = await fleetHarness([snapshot('env-a', { name: 'alpha', status: 'stopped' })], {
    controller: {
      status: 409,
      body: { type: 'admission-blocked', title: 'Admission blocked', status: 409 },
    },
  });
  try {
    await showHidden(refused);
    await refused.invoke(START_ENVIRONMENT_COMMAND_ID, environmentRow(refused, 'env-a'));
    assert.strictEqual(refused.host.errors.length, 1);
    assert.strictEqual(publishedContext(refused.host, HIDDEN_LIST_CONTEXT_KEY), true);
  } finally {
    await refused.close();
  }
});

// The confirm a start waits on is not instant, so the row shows it is under way: from the press
// until the controller answers, its icon spins in the stopped grey and it offers no second Start.
// An accepted start then swaps the view back to the default list; a refused one puts the stopped
// icon and Start back.
test('a start in flight spins the row until the controller answers', async () => {
  const pending = ENVIRONMENT_ROW_CONTEXT + ' reset delete rename';
  const harness = await fleetHarness([snapshot('env-a', { name: 'alpha', status: 'stopped' })]);
  try {
    await showHidden(harness);
    harness.controller.hold.add('/environments/env-a/start');
    const press = harness.invoke(START_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));
    await waitFor(
      () => asked(harness, '/environments/env-a/start') === 1,
      'the start to reach the controller'
    );
    await contextSettle(harness, 'env-a', pending);
    const spinning = (await items(harness))[0];
    assert.strictEqual(spinning.iconPath?.id, 'loading~spin');
    assert.strictEqual(spinning.iconPath?.color?.id, 'disabledForeground');
    assert.strictEqual(publishedContext(harness.host, HIDDEN_LIST_CONTEXT_KEY), true);

    harness.controller.release();
    await press;
    assert.strictEqual(publishedContext(harness.host, HIDDEN_LIST_CONTEXT_KEY), false);
  } finally {
    await harness.close();
  }

  const refused = await fleetHarness([snapshot('env-a', { name: 'alpha', status: 'stopped' })], {
    controller: {
      status: 409,
      body: { type: 'admission-blocked', title: 'Admission blocked', status: 409 },
    },
  });
  try {
    await showHidden(refused);
    refused.controller.hold.add('/environments/env-a/start');
    const press = refused.invoke(START_ENVIRONMENT_COMMAND_ID, environmentRow(refused, 'env-a'));
    await contextSettle(refused, 'env-a', pending);
    refused.controller.release();
    await press;
    assert.strictEqual(refused.host.errors.length, 1);
    await contextSettle(refused, 'env-a', ENVIRONMENT_ROW_CONTEXT + ' start reset delete rename');
    assert.strictEqual((await items(refused))[0].iconPath?.id, 'vm-outline');
  } finally {
    await refused.close();
  }
});

// The window's own environment is always shown. The attachment resolves after the first render, so
// a cleanly stopped one is counted as hidden until it does, and then moves into the default list.
test('the attached environment moves into the default list when the attachment resolves', async () => {
  const harness = await openHarness(
    [connectable('env-a', { status: 'stopped' }), connectable('env-b')],
    { workspaceAuthority: 'ssh-remote+ubuntu@env-a.home' }
  );
  try {
    await waitFor(
      () => decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-a') !== undefined,
      'the attachment to resolve'
    );
    await labelsSettle(harness, ['env-a', 'env-b']);

    assert.deepStrictEqual(environmentsView(harness).descriptions, ['1 stopped', undefined]);
    assert.deepStrictEqual(
      harness.host.contexts
        .filter((entry) => entry.key === HIDDEN_ENVIRONMENTS_CONTEXT_KEY)
        .map((entry) => entry.value),
      ['some', 'none']
    );
    await harness.invoke(SHOW_HIDDEN_LIST_COMMAND_ID);
    assert.deepStrictEqual(rows(harness), []);
  } finally {
    await harness.close();
  }
});

// R7: a shown managed row carries the badge `M` through the same decoration provider as the
// attached marker, beside it on an attached managed row, and its hover names the client.
test('a managed row carries the M badge and names its client, beside the attached marker', async () => {
  const harness = await openHarness(
    [
      connectable('env-a', { managedBy: 'pilot' }),
      connectable('env-b', { managedBy: 'pilot' }),
      connectable('env-c'),
    ],
    { workspaceAuthority: 'ssh-remote+ubuntu@env-b.home' }
  );
  try {
    await waitFor(
      () => decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-b') !== undefined,
      'the attachment to resolve'
    );
    await labelsSettle(harness, ['env-b', 'env-c']);

    const both = decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-b');
    assert.strictEqual(both?.badge, '●M');
    assert.ok(both?.color !== undefined, 'the attached managed row lost its colour');
    assert.strictEqual(
      both?.tooltip,
      'This window is attached to this environment · Managed by pilot'
    );
    assert.strictEqual(decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-c'), undefined);
    const [attachedRow] = await items(harness);
    assert.ok(hoverLines(attachedRow).includes('Managed by pilot'));

    await harness.invoke(SHOW_HIDDEN_LIST_COMMAND_ID);
    const [managedRow] = await items(harness);
    assert.strictEqual(managedRow.id, 'env-a');
    const managed = decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-a');
    assert.strictEqual(managed?.badge, 'M');
    assert.strictEqual(managed?.color, undefined);
    assert.strictEqual(managed?.tooltip, 'Managed by pilot');
    assert.ok(hoverLines(managedRow).includes('Managed by pilot'));
  } finally {
    await harness.close();
  }
});

// --- "Open environment…" (R6) --------------------------------------------------------------

// What one step of the pick showed: a separator as `-- <label>`, an item as `<label>` and, where
// it carries one, ` (<description>)`.
function promptShown(harness: Harness, index: number): string[] {
  const prompt = harness.host.quickPickPrompts[index];
  assert.ok(prompt !== undefined, 'step ' + (index + 1) + ' was not shown');
  return prompt.items.map((item) =>
    item.kind === -1
      ? '-- ' + item.label
      : item.label + (item.description === undefined ? '' : ' (' + item.description + ')')
  );
}

// V06: every environment the window holds — the ones the default list hides included — under the
// three separators, natural order within each, each item showing its status. Dismissing it does
// nothing further.
test('Open Environment lists the whole fleet under running, stopped and managed', async () => {
  const harness = await splitHarness();
  try {
    await harness.invoke(OPEN_ENVIRONMENT_COMMAND_ID);

    assert.strictEqual(harness.host.quickPickPrompts.length, 1);
    assert.deepStrictEqual(promptShown(harness, 0), [
      '-- running',
      'KubeCoder-2 (running)',
      'KubeCoder-10 (running)',
      '-- stopped',
      'KubeCoder-3 (stopped)',
      '-- managed',
      'KubeCoder-1 (running)',
      'KubeCoder-20 (stopped)',
      'pilot-1 (error)',
    ]);
    assert.deepStrictEqual(harness.host.quickPickPrompts[0].options, {
      title: 'Open an environment',
      placeHolder: 'Pick an environment, or type to filter',
    });
    // The pick leaves the view on the list it was showing.
    assert.deepStrictEqual(await labels(harness), DEFAULT_LABELS);
    assert.deepStrictEqual(verbCalls(harness), []);
  } finally {
    await harness.close();
  }
});

// The second step is the picked environment's row verbs, and the one chosen runs the command the
// row's button runs: a cleanly stopped environment — hidden from the default list — started from
// the pick posts the same `start` its row's button does.
test('a picked environment offers its row verbs, and the verb runs the row command', async () => {
  const harness = await fleetHarness([snapshot('env-a', { name: 'alpha', status: 'stopped' })], {
    quickPickAnswers: [1, 0],
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_COMMAND_ID);

    assert.deepStrictEqual(promptShown(harness, 0), ['-- stopped', 'alpha (stopped)']);
    assert.deepStrictEqual(promptShown(harness, 1), [
      'Start Environment',
      'Reset',
      'Delete',
      'Rename',
    ]);
    assert.deepStrictEqual(harness.host.quickPickPrompts[1].options, {
      title: 'alpha',
      placeHolder: 'Pick what to do with alpha',
    });
    const ran = harness.host.executions.filter(
      (execution) => execution.command === START_ENVIRONMENT_COMMAND_ID
    );
    assert.strictEqual(ran.length, 1);
    assert.strictEqual((ran[0].args[0] as Environment).envId, 'env-a');
    assert.deepStrictEqual(verbCalls(harness), [
      { method: 'POST', url: '/environments/env-a/start', body: undefined },
    ]);
    assert.deepStrictEqual(harness.host.warnings, []);
  } finally {
    await harness.close();
  }
});

// A destructive verb confirms from the pick exactly as from the row's menu: a dismissed modal
// deletes nothing, an answered one deletes.
test('a destructive verb picked confirms as the row does', async () => {
  const harness = await fleetHarness([shareable()], {
    quickPickAnswers: [1, 4, 1, 4],
    warningAnswers: [undefined, 'Delete'],
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_COMMAND_ID);
    assert.deepStrictEqual(promptShown(harness, 1), [
      'Stop Environment',
      'Create Session',
      'Open Files over SMB',
      'Restart',
      'Delete',
      'Rename',
    ]);
    assert.strictEqual(harness.host.warnings.length, 1);
    assert.deepStrictEqual(verbCalls(harness), []);

    await harness.invoke(OPEN_ENVIRONMENT_COMMAND_ID);
    assert.strictEqual(harness.host.warnings.length, 2);
    const raised = harness.host.warnings[1];
    assert.strictEqual(raised.message, 'Delete alpha?');
    assert.strictEqual(raised.modal, true);
    assert.deepStrictEqual(verbCalls(harness), [
      { method: 'DELETE', url: '/environments/env-a', body: undefined },
    ]);
  } finally {
    await harness.close();
  }
});

// Scripts the next pick step to stay open until the function returned answers it, by INDEX as
// `quickPickAnswers` does: what lands on the stream meanwhile is what the extension reads after.
function heldPick(harness: Harness): (at: number | undefined) => void {
  let answer: (at: number | undefined) => void = () => undefined;
  harness.host.quickPickAnswers.push(
    new Promise<number | undefined>((resolve) => {
      answer = resolve;
    })
  );
  return answer;
}

// The second step is read off the fleet once an environment is picked, not off the first step's
// list: one that started while the first step was showing offers a running row's verbs, and one
// that went is reported gone and offers nothing.
test('the second step follows the fleet as it stands once one is picked', async () => {
  const harness = await fleetHarness([snapshot('env-a', { name: 'alpha', status: 'stopped' })]);
  try {
    const pickStarted = heldPick(harness);
    const started = harness.invoke(OPEN_ENVIRONMENT_COMMAND_ID);
    await waitFor(() => harness.host.quickPickPrompts.length === 1, 'the first step to show');
    assert.deepStrictEqual(promptShown(harness, 0), ['-- stopped', 'alpha (stopped)']);
    harness.controller.stream.push('state', snapshot('env-a', { name: 'alpha', status: 'running' }));
    await labelsSettle(harness, ['alpha']);
    pickStarted(1);
    await started;
    assert.deepStrictEqual(promptShown(harness, 1), [
      'Stop Environment',
      'Create Session',
      'Restart',
      'Delete',
      'Rename',
    ]);

    const pickGone = heldPick(harness);
    const gone = harness.invoke(OPEN_ENVIRONMENT_COMMAND_ID);
    await waitFor(() => harness.host.quickPickPrompts.length === 3, 'the first step to show');
    harness.controller.stream.push('gone', { envId: 'env-a' });
    await labelsSettle(harness, []);
    pickGone(1);
    await gone;
    assert.strictEqual(harness.host.quickPickPrompts.length, 3);
    assert.deepStrictEqual(harness.host.errors, ['KubeCoder: alpha is no longer in the fleet.']);
    assert.deepStrictEqual(verbCalls(harness), []);
  } finally {
    await harness.close();
  }
});

// Dismissing either step runs nothing.
test('a dismissed pick runs nothing', async () => {
  const harness = await fleetHarness([shareable()], { quickPickAnswers: [undefined, 1] });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_COMMAND_ID);
    assert.strictEqual(harness.host.quickPickPrompts.length, 1);

    await harness.invoke(OPEN_ENVIRONMENT_COMMAND_ID);
    assert.strictEqual(harness.host.quickPickPrompts.length, 3);

    assert.deepStrictEqual(
      harness.host.executions.filter((execution) => execution.command !== 'setContext'),
      []
    );
    assert.deepStrictEqual(verbCalls(harness), []);
    assert.deepStrictEqual(harness.host.warnings, []);
  } finally {
    await harness.close();
  }
});

// The open pairs follow the settings and this window's attachment as the row's do: the pair the
// window is attached over comes off, the other stays and opens the folder its redirect names.
test('the pick offers the open pairs the row carries, and opens over them', async () => {
  const harness = await openHarness([connectable()], { quickPickAnswers: [1, 0] });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_COMMAND_ID);
    assert.deepStrictEqual(promptShown(harness, 1).slice(0, 5), [
      'Open over SSH',
      'Open over SSH in a New Window',
      'Open over the Tunnel',
      'Open over the Tunnel in a New Window',
      'Stop Environment',
    ]);
    assert.strictEqual(harness.host.openedFolders.length, 1);
    assert.strictEqual(harness.host.openedFolders[0].forceNewWindow, false);
  } finally {
    await harness.close();
  }

  const attached = await openHarness([connectable()], {
    workspaceAuthority: 'ssh-remote+ubuntu@env-a.home',
    quickPickAnswers: [1, undefined],
  });
  try {
    await waitFor(
      () => decorationFor(attached.host, ENV_ROW_SCHEME + ':/env-a') !== undefined,
      'the attachment to resolve'
    );
    await attached.invoke(OPEN_ENVIRONMENT_COMMAND_ID);
    assert.deepStrictEqual(promptShown(attached, 1).slice(0, 3), [
      'Open over the Tunnel',
      'Open over the Tunnel in a New Window',
      'Stop Environment',
    ]);
  } finally {
    await attached.close();
  }

  const settingOff = await openHarness([connectable()], {
    settings: { 'kubecoderDesktop.showTunnelActions': false },
    quickPickAnswers: [1, undefined],
  });
  try {
    await settingOff.invoke(OPEN_ENVIRONMENT_COMMAND_ID);
    assert.deepStrictEqual(promptShown(settingOff, 1).slice(0, 3), [
      'Open over SSH',
      'Open over SSH in a New Window',
      'Stop Environment',
    ]);
  } finally {
    await settingOff.close();
  }
});

// R24: an environment opens on its sessions. The row is the session's title, the folder rides it
// in the TUI's display form (D087), and the icon is the sparkle the in-pod extension gives the
// same session's terminal panel.
test('an environment opens on its sessions', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: RUNNING },
  });
  try {
    await rowsSettle(harness, 1);
    await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
    const children = await childItems(harness, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(
      children.map((item) => item.label),
      ['Reviewing the deploy chart', 'Porting the title algorithm']
    );
    assert.deepStrictEqual(
      children.map((item) => item.description),
      ['DesignAssistant', '/home/ubuntu']
    );
    assert.deepStrictEqual(
      children.map((item) => item.iconPath?.id),
      ['sparkle', 'sparkle']
    );
    assert.deepStrictEqual(
      children.map((item) => item.iconPath?.color?.id),
      ['charts.green', 'disabledForeground']
    );
    // The child ids sit under the env-id, out of the id space the environment rows use.
    assert.deepStrictEqual(
      children.map((item) => item.id),
      ['env-a::claude', 'env-a::claude-2']
    );
    // A session is a leaf: nothing hangs off it.
    assert.deepStrictEqual(await childrenOf(harness, (await childrenOf(harness, environmentRow(harness, 'env-a')))[0]), []);
  } finally {
    await harness.close();
  }
});

// The hover over a session, and the flag it must not carry: the title is free text off a Claude
// transcript, so a `$(…)` in it would become a glyph under `supportThemeIcons`.
test('a session hover is markdown and is not icon-bearing', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: RUNNING },
  });
  try {
    await rowsSettle(harness, 1);
    await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
    const [first] = await childItems(harness, environmentRow(harness, 'env-a'));
    const tooltip = markdownTooltip(first);

    assert.ok(tooltip?.value.startsWith('**Reviewing the deploy chart**'), tooltip?.value);
    assert.ok(tooltip?.value.includes('`/work/DesignAssistant`'), tooltip?.value);
    assert.strictEqual(tooltip?.supportThemeIcons, undefined);
  } finally {
    await harness.close();
  }
});

// R4: the twistie says there is something under this row. A row that IS a KubeCoder environment
// already says sessions are what it could hold, so the expander is drawn only where a set is
// actually held, and its absence is what says there are none — which is why no "No sessions" row
// stands in for one. The set is the whole of the question: an environment that is not running
// still reports the sessions it last had, and it opens on them — the errored one in the default
// list, and the cleanly stopped one in the hidden list.
test('an environment opens on its sessions, and only while it holds some', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: {
      status: 200,
      body: {
        items: [
          snapshot('env-a', { name: 'alpha', status: 'running' }),
          snapshot('env-b', { name: 'bravo', status: 'stopped' }),
          snapshot('env-c', { name: 'charlie', status: 'error' }),
        ],
      },
    },
  });
  try {
    await rowsSettle(harness, 2);

    // Every env is seeded with a frame on connect, the empty ones included: nothing opens yet.
    for (const envId of ['env-a', 'env-c']) {
      await pushSessions(harness, envId, []);
    }
    assert.deepStrictEqual(
      (await items(harness)).map((item) => item.collapsibleState),
      [0, 0]
    );

    // A set arriving is what draws the twistie, on the errored environment as much as on the
    // running one.
    await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
    await pushSessions(harness, 'env-c', TWO_SESSIONS.sessions);
    assert.deepStrictEqual(
      (await items(harness)).map((item) => item.collapsibleState),
      [1, 1]
    );

    // The frame is whole-set, so a set that empties elsewhere takes the twistie away again.
    await pushSessions(harness, 'env-a', []);
    assert.deepStrictEqual(
      (await items(harness)).map((item) => item.collapsibleState),
      [0, 1]
    );

    // And on the stopped environment, in the hidden list: its set is the last its worker
    // reported, and it lingers.
    await showHidden(harness);
    await pushSessions(harness, 'env-b', []);
    assert.deepStrictEqual(
      (await items(harness)).map((item) => item.collapsibleState),
      [0]
    );
    await pushSessions(harness, 'env-b', TWO_SESSIONS.sessions);
    assert.deepStrictEqual(
      (await items(harness)).map((item) => item.collapsibleState),
      [1]
    );
  } finally {
    await harness.close();
  }
});

// R3: the headless rows sit below the interactive ones and read as secondary at a glance. The
// mute is a `FileDecorationProvider` colour over a synthetic `resourceUri`, which is the one
// mechanism that reaches a row's LABEL — the same one the attached-environment marker uses, told
// apart from it by its scheme. Everything else about the row is what it always was: the worker's
// title, the `/work`-relative folder, the state's own icon tint, and its stop verb (a headless
// row never carries the attach token, and this window is attached to nothing).
test('the headless rows follow the interactive ones, muted', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: RUNNING },
  });
  try {
    await rowsSettle(harness, 1);
    await pushSessions(harness, 'env-a', MIXED_SESSIONS);
    const children = await childItems(harness, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(
      children.map((item) => item.label),
      [
        'Reviewing the deploy chart',
        'Sweeping the backlog',
        'Re-running the gate',
        'Porting the title algorithm',
      ]
    );
    // An interactive row is addressed for muting not at all: no resource, no decoration.
    assert.deepStrictEqual(
      children.map((item) => item.resourceUri?.scheme),
      [undefined, SESSION_ROW_SCHEME, SESSION_ROW_SCHEME, SESSION_ROW_SCHEME]
    );
    assert.deepStrictEqual(
      children.map((item) => item.resourceUri?.path),
      [undefined, '/env-a::agent-1', '/env-a::agent-2', '/env-a::claude-2']
    );
    assert.strictEqual(
      decorationFor(harness.host, SESSION_ROW_SCHEME + ':/env-a::agent-1')?.color?.id,
      'disabledForeground'
    );
    // The scheme is the whole gate on the session half, so the marker's own resource keeps
    // answering the marker's decoration.
    assert.strictEqual(decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-a'), undefined);

    // The rest of the row is untouched by the mute: the folder, the state's tint, and the stop.
    assert.deepStrictEqual(
      children.map((item) => item.description),
      ['DesignAssistant', 'KubeCoder', 'KubeCoder', '/home/ubuntu']
    );
    assert.deepStrictEqual(
      children.map((item) => item.iconPath?.color?.id),
      ['charts.green', 'charts.green', 'disabledForeground', 'disabledForeground']
    );
    for (const item of children) {
      assert.ok(
        (item.contextValue || '').includes(SESSION_STOP_TOKEN),
        item.label + ' offers no stop'
      );
    }
  } finally {
    await harness.close();
  }
});

// The lingering set: nothing clears it when an environment stops, so its rows stay on the tree —
// visible, muted, and carrying no verb at all. The gate is the ENVIRONMENT's status and nothing
// else, which is what an environment coming back shows: the same rows regain their buttons with
// no new frame.
test('a stopped environment keeps its rows, verb-less, until it runs again', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: {
      status: 200,
      body: {
        items: [
          snapshot('env-a', { name: 'alpha', status: 'running' }),
          snapshot('env-b', { name: 'bravo', status: 'stopped' }),
        ],
      },
    },
  });
  try {
    await rowsSettle(harness, 1);
    await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
    // The stopped environment is cleanly stopped, so its row is in the hidden list.
    await showHidden(harness);
    await pushSessions(harness, 'env-b', TWO_SESSIONS.sessions);

    const lingering = await childItems(harness, environmentRow(harness, 'env-b'));
    assert.deepStrictEqual(
      lingering.map((item) => item.label),
      ['Reviewing the deploy chart', 'Porting the title algorithm']
    );
    // No token past the kind marker, so the manifest draws no button on any of them.
    assert.deepStrictEqual(
      lingering.map((item) => item.contextValue),
      [SESSION_ROW_CONTEXT, SESSION_ROW_CONTEXT]
    );
    // Muted, both of them — the interactive row included, which is what the environment's status
    // adds over the headless rule. A `running` state on a lingering row is the last thing its
    // worker said, so the icon does not report it as live either.
    assert.deepStrictEqual(
      lingering.map((item) => item.resourceUri?.scheme),
      [SESSION_ROW_SCHEME, SESSION_ROW_SCHEME]
    );
    assert.deepStrictEqual(
      lingering.map((item) => item.iconPath?.color?.id),
      ['disabledForeground', 'disabledForeground']
    );
    assert.strictEqual(
      decorationFor(harness.host, SESSION_ROW_SCHEME + ':/env-b::claude')?.color?.id,
      'disabledForeground'
    );

    // The same set under the running environment is live: the rows carry their verbs, and the
    // worker being reachable or not is no part of the question — an action that does not go
    // through is reported instead.
    await harness.invoke(SHOW_DEFAULT_LIST_COMMAND_ID);
    const live = await childItems(harness, environmentRow(harness, 'env-a'));
    assert.deepStrictEqual(
      live.map((item) => item.contextValue),
      [
        SESSION_ROW_CONTEXT + ' ' + SESSION_STOP_TOKEN,
        SESSION_ROW_CONTEXT + ' ' + SESSION_STOP_TOKEN,
      ]
    );

    // The environment coming back is what makes its rows live again, off the state frame alone —
    // and running, it is a row of the default list.
    harness.controller.stream.push(
      'state',
      snapshot('env-b', { name: 'bravo', status: 'running' })
    );
    await rowsSettle(harness, 2);
    assert.deepStrictEqual(
      (await childItems(harness, environmentRow(harness, 'env-b'))).map(
        (item) => item.contextValue
      ),
      [
        SESSION_ROW_CONTEXT + ' ' + SESSION_STOP_TOKEN,
        SESSION_ROW_CONTEXT + ' ' + SESSION_STOP_TOKEN,
      ]
    );
  } finally {
    await harness.close();
  }
});

// A set that moves anywhere — the `kc` TUI, the bot, another window — reaches an open row when
// its frame lands, in place and with no press. That is the whole of the refresh policy.
test('a pushed session set moves an open row in place', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: RUNNING },
  });
  try {
    await rowsSettle(harness, 1);
    await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
    await pushSessions(harness, 'env-a', [TWO_SESSIONS.sessions[1]]);

    const children = await childItems(harness, environmentRow(harness, 'env-a'));
    assert.deepStrictEqual(
      children.map((item) => item.label),
      ['Porting the title algorithm']
    );

    // The env's own projection carries nothing of the set (the `state` frame stays as quiet as it
    // was), and a state frame therefore leaves the rows exactly as they stand.
    harness.controller.stream.push(
      'state',
      snapshot('env-a', { name: 'renamed', status: 'running' })
    );
    await labelsSettle(harness, ['renamed']);
    assert.strictEqual(heldChildren(harness, 'env-a').length, 1);
  } finally {
    await harness.close();
  }
});

// The connect seed. The controller fills a subscriber's session slots before it yields its first
// step, so those frames cross the socket in the SAME write as the response headers — ahead of the
// fetch that drops every set on its way in. They are the only word on a set this window will get:
// nothing fetches one, and the channel suppresses a republication of a set that has not moved, so
// a window that lost them would draw a running environment as holding no sessions until somebody
// started or ended one.
test('the connect seed survives the fetch that drops the session sets', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: RUNNING },
    streamSeed: [{ event: 'sessions', data: { envId: 'env-a', sessions: TWO_SESSIONS.sessions } }],
  });
  try {
    await rowsSettle(harness, 1);
    await settle();

    assert.strictEqual(heldChildren(harness, 'env-a').length, 2);
    assert.deepStrictEqual(
      (await items(harness)).map((item) => item.collapsibleState),
      [1]
    );
  } finally {
    await harness.close();
  }
});

// The 15 s revalidation and the per-environment list fetch behind it are gone with the policy that
// needed them: the window asks the controller for a session list not once — not to open a row, not
// on a fold, and not on a re-render.
test('the window asks the controller for no session list at all', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: RUNNING },
  });
  try {
    await rowsSettle(harness, 1);
    await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
    await childItems(harness, environmentRow(harness, 'env-a'));

    harness.controller.stream.push(
      'state',
      snapshot('env-a', { name: 'renamed', status: 'running' })
    );
    await labelsSettle(harness, ['renamed']);
    await childItems(harness, environmentRow(harness, 'env-a'));

    assert.strictEqual(askedWith(harness, 'GET', SESSIONS_PATH), 0);
  } finally {
    await harness.close();
  }
});

// R9: capacity is read while the operator can see it, and not otherwise. A view collapsed to its
// header — or one whose container was never opened — is `visible === false`, and costs the
// controller nothing.
test('capacity is read when the panel becomes visible, and not before', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: RUNNING },
    routes: { '/capacity': { status: 200, body: CAPACITY } },
  });
  try {
    await rowsSettle(harness, 1);
    assert.strictEqual(asked(harness, '/capacity'), 0);
    assert.deepStrictEqual(await capacityItems(harness), []);

    capacityView(harness).setVisible(true);
    await waitFor(() => asked(harness, '/capacity') === 1, 'capacity to be read');
    const shown = await capacityItems(harness);

    assert.deepStrictEqual(
      shown.map((item) => item.label),
      ['Memory', 'Committed', 'Running environments', 'Node']
    );
    assert.deepStrictEqual(
      shown.map((item) => item.description),
      ['21.0Gi / 60.0Gi · 35.0%', '9.0Gi', '1 / 5', 'srvk8s4']
    );
    // The breakdown folds into the count row, whose stable id is what lets the host remember
    // whether the operator had it open.
    assert.deepStrictEqual(
      shown.map((item) => item.collapsibleState),
      [0, 0, 1, 0]
    );
    assert.deepStrictEqual(
      shown.map((item) => item.id),
      ['memory', 'committed', 'environments', 'node']
    );
    const breakdown = await capacityItems(
      harness,
      ((await capacityProvider(harness).getChildren()) as unknown[])[2]
    );
    // The env is labelled by the name the fleet tree draws for it, not by its id.
    assert.deepStrictEqual(
      breakdown.map((item) => item.label),
      ['alpha']
    );
    assert.strictEqual(breakdown[0].description, '1.2Gi / 9.0Gi');
  } finally {
    await harness.close();
  }
});

// A window holding a credential, on a running fleet, with the capacity panel open: the read that
// opening it causes has landed and the tick behind it is scheduled, so what each test below drives
// from here is the cadence and nothing else.
async function capacityHarness(options: HarnessOptions = {}): Promise<Harness> {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: RUNNING },
    routes: { '/capacity': { status: 200, body: CAPACITY } },
    ...options,
  });
  await rowsSettle(harness, 1);
  capacityView(harness).setVisible(true);
  await waitFor(() => asked(harness, '/capacity') === 1, 'the panel to be read when it opens');
  await waitFor(() => harness.clock.pending() === 1, 'the tick to be scheduled');
  return harness;
}

// The figures are a function of which environments hold a pod, so a fleet that moved is figures
// that moved — and the stream is what says so. The read that follows a frame is immediate unless
// another read went inside the gap: a provisioning burst is many frames within seconds, and the
// gap is what bounds what they cost.
test('a visible panel is re-read when the fleet moves, no sooner than the gap', async () => {
  const harness = await capacityHarness();
  try {
    // Inside the gap, so this frame's read waits it out rather than going with the frame. What
    // witnesses that is the TIMER: a read the panel held back is one due when the gap is, and a
    // read that went holds none while it is in flight — so the suppression is read off the panel
    // rather than off a request count that a loopback still in flight has yet to move.
    harness.controller.stream.push('state', snapshot('env-b', { name: 'bravo' }));
    await rowsSettle(harness, 2);
    assert.strictEqual(harness.clock.nextDueIn(), CAPACITY_MIN_READ_GAP_MS);
    assert.strictEqual(asked(harness, '/capacity'), 1);

    await harness.clock.advance(CAPACITY_MIN_READ_GAP_MS - 1);
    // A millisecond short of the gap: the read is still the timer's to fire.
    assert.strictEqual(harness.clock.nextDueIn(), 1);
    assert.strictEqual(asked(harness, '/capacity'), 1);
    await harness.clock.advance(1);
    await waitFor(() => asked(harness, '/capacity') === 2, 'capacity to be re-read');

    // Past the gap, a frame is read at once: no clock moves between the push and the read.
    await harness.clock.advance(CAPACITY_MIN_READ_GAP_MS);
    harness.controller.stream.push('gone', { envId: 'env-b' });
    await waitFor(() => asked(harness, '/capacity') === 3, 'capacity to be read with the frame');

    // A session set moving is neither a pod nor a transport, so it asks for nothing — not now,
    // and not when the gap it would have waited out has passed.
    await waitFor(() => harness.clock.pending() === 1, 'the tick to be scheduled');
    await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
    // The timer the panel holds is still the tick it was holding: the frame scheduled no read.
    assert.strictEqual(harness.clock.nextDueIn(), CAPACITY_TICK_MS);
    await harness.clock.advance(CAPACITY_MIN_READ_GAP_MS * 2);
    assert.strictEqual(asked(harness, '/capacity'), 3);
  } finally {
    await harness.close();
  }
});

// B5: `usedMemory` is a node-wide metrics sample that moves with no relation to the fleet's
// projections, so a fleet that pushes no frame is not a fleet whose figures stand still. The tick
// is what a quiet fleet is re-read on — without it the panel presents the reading taken when it
// was opened, hours old, as current.
test('a quiet fleet is re-read on the tick', async () => {
  const harness = await capacityHarness();
  try {
    await harness.clock.advance(CAPACITY_TICK_MS - 1);
    assert.strictEqual(asked(harness, '/capacity'), 1);

    await harness.clock.advance(1);
    await waitFor(() => asked(harness, '/capacity') === 2, 'the tick to re-read the figures');
    await waitFor(() => harness.clock.pending() === 1, 'the next tick to be scheduled');

    await harness.clock.advance(CAPACITY_TICK_MS);
    await waitFor(() => asked(harness, '/capacity') === 3, 'the tick to re-read the figures');

    // The stream said nothing throughout: the tick is the whole reason these reads went.
    assert.strictEqual(harness.controller.stream.connections, 1);
  } finally {
    await harness.close();
  }
});

// The tick is bounded by the same fact every other capacity read is: a panel the operator cannot
// see costs the controller nothing, and holds no timer while it is closed.
test('a panel that is not visible is not ticked and holds no timer', async () => {
  const harness = await capacityHarness();
  try {
    capacityView(harness).setVisible(false);
    assert.strictEqual(harness.clock.pending(), 0);

    await harness.clock.advance(CAPACITY_TICK_MS * 3);

    assert.strictEqual(asked(harness, '/capacity'), 1);
  } finally {
    await harness.close();
  }
});

// The gap governs the fleet's frames, not the operator's own move: a panel that has just been
// opened shows the fleet as it stands rather than an answer held back for ten seconds.
test('the panel becoming visible is read at once, gap or no gap', async () => {
  const harness = await capacityHarness();
  try {
    capacityView(harness).setVisible(false);
    capacityView(harness).setVisible(true);
    await waitFor(() => asked(harness, '/capacity') === 2, 'the reopened panel to be read');

    // Not one millisecond passed between the two reads, so nothing but the visibility released it.
    assert.strictEqual(harness.clock.now(), 0);
  } finally {
    await harness.close();
  }
});

// The other move the gap does not govern: a credential landing. The panel it takes live holds
// nothing until a read fills it, so pacing that read would leave the figures blank for whatever
// is left of the gap since the last one, behind a press the operator has just made.
test('a credential landing is read at once, gap or no gap', async () => {
  const harness = await capacityHarness({ inputBoxAnswers: [CREDENTIAL] });
  try {
    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);
    assert.deepStrictEqual(await capacityItems(harness), []);

    await harness.invoke(ENTER_CREDENTIAL_COMMAND_ID);
    await waitFor(() => asked(harness, '/capacity') === 2, 'the credential landing to be read');

    // Not one millisecond passed since the read the panel opened with, so nothing but the
    // credential released this one.
    assert.strictEqual(harness.clock.now(), 0);
  } finally {
    await harness.close();
  }
});

// S17, the other end of the same cadence. A burst arriving under a read in flight collapses into
// exactly ONE further read, and that read waits the gap out rather than going the instant the
// read in flight lands.
test('a burst under a read in flight is one further read, which waits the gap out', async () => {
  const harness = await capacityHarness();
  try {
    await harness.clock.advance(CAPACITY_MIN_READ_GAP_MS);
    harness.controller.hold.add('/capacity');

    harness.controller.stream.push('state', snapshot('env-b', { name: 'bravo' }));
    await waitFor(() => asked(harness, '/capacity') === 2, 'the second read to be in flight');
    // Nothing is scheduled while a read is in flight: what the frames below ask for is decided
    // when it lands.
    assert.strictEqual(harness.clock.pending(), 0);

    harness.controller.stream.push('state', snapshot('env-c', { name: 'charlie' }));
    harness.controller.stream.push('state', snapshot('env-d', { name: 'delta' }));
    await rowsSettle(harness, 4);
    harness.controller.stream.push('gone', { envId: 'env-d' });
    await rowsSettle(harness, 3);

    harness.controller.release();
    await waitFor(() => harness.clock.pending() === 1, 'one further read to be scheduled');
    assert.strictEqual(asked(harness, '/capacity'), 2);

    await harness.clock.advance(CAPACITY_MIN_READ_GAP_MS - 1);
    assert.strictEqual(asked(harness, '/capacity'), 2);
    await harness.clock.advance(1);
    await waitFor(() => asked(harness, '/capacity') === 3, 'the further read to go');

    // One further read, not four: the burst collapsed into it.
    await harness.clock.advance(CAPACITY_TICK_MS - 1);
    assert.strictEqual(asked(harness, '/capacity'), 3);
  } finally {
    await harness.close();
  }
});

// The credential the read was made with is gone by the time it lands, so its answer is one to a
// question that no longer stands — and the panel the welcome contents need empty stays empty.
test('a capacity answer landing after the credential was dropped is discarded', async () => {
  const harness = await capacityHarness();
  try {
    await harness.clock.advance(CAPACITY_MIN_READ_GAP_MS);
    harness.controller.hold.add('/capacity');
    harness.controller.stream.push('state', snapshot('env-b', { name: 'bravo' }));
    await waitFor(() => asked(harness, '/capacity') === 2, 'the second read to be in flight');

    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);
    await settle();
    harness.controller.release();
    await settle();

    assert.deepStrictEqual(await capacityItems(harness), []);
    assert.strictEqual(harness.clock.pending(), 0);
  } finally {
    await harness.close();
  }
});

// The tick ends with the extension, the way the stream's connection and the self-update's own
// timer do: an unloaded window leaves nothing behind to fire.
test('an unloaded window leaves no capacity timer behind', async () => {
  const harness = await capacityHarness();
  try {
    await harness.close();

    assert.strictEqual(harness.clock.pending(), 0);
  } finally {
    await harness.close();
  }
});

// A machine with no credential has nothing to ask with, and the figures are not the panel's
// first-run surface: the view stays empty rather than showing a refusal row.
test('a machine holding no credential reads no capacity, open panel or not', async () => {
  const harness = await startHarness();
  try {
    capacityView(harness).setVisible(true);
    await settle();

    assert.deepStrictEqual(harness.controller.requests, []);
    assert.deepStrictEqual(await capacityItems(harness), []);
  } finally {
    await harness.close();
  }
});

// The credential going takes the figures with it, the way it takes the fleet: they were read with
// a credential the window no longer holds.
test('clearing the credential empties the capacity panel', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 200, body: RUNNING },
    routes: { '/capacity': { status: 200, body: CAPACITY } },
  });
  try {
    await rowsSettle(harness, 1);
    capacityView(harness).setVisible(true);
    await waitFor(() => asked(harness, '/capacity') === 1, 'capacity to be read');

    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);
    await settle();

    assert.deepStrictEqual(await capacityItems(harness), []);
    assert.strictEqual(asked(harness, '/capacity'), 1);
  } finally {
    await harness.close();
  }
});

// --- the create verb (R10, R30) ------------------------------------------------------------

// One repo, as the controller's MRU and its search both surface one.
const RECENT_REPOS = {
  items: [
    { repo: 'KubeCoderApp/KubeCoder', namespace: 'KubeCoderApp', name: 'KubeCoder' },
    { repo: 'pvginkel/DesignAssistant', namespace: 'pvginkel', name: 'DesignAssistant' },
  ],
};

// A create the admission gate refuses (D023): a problem document, reported with the controller's
// own words.
const ADMISSION_BLOCKED = {
  type: 'admission-blocked',
  title: 'Admission blocked',
  status: 409,
  detail: 'srvk8s4 has reached its configured maxEnvironments',
};

// The picker the create verb opened, once the host has been handed it.
async function openedPicker(harness: Harness): Promise<RecordedQuickPick> {
  await waitFor(() => harness.host.quickPicks.length === 1, 'the repo picker to open');
  return harness.host.quickPicks[0];
}

// The rows on screen: the picker's last assigned list, read as the picks lib/create.ts built.
function pickerRows(picker: RecordedQuickPick): Array<{ label: string; repo?: string }> {
  return picker.items as Array<{ label: string; repo?: string }>;
}

async function pickerSettled(harness: Harness, picker: RecordedQuickPick): Promise<void> {
  await waitFor(() => asked(harness, '/repos/recent') === 1, 'the recents to be read');
  await waitFor(() => picker.busy === false, 'the picker to settle');
}

// A window that can create: a credential, an empty fleet, and the MRU behind the picker.
function creatingHarness(controller?: { status: number; body: unknown }): Promise<Harness> {
  return startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: controller || { status: 200, body: { items: [] } },
    routes: { '/repos/recent': { status: 200, body: RECENT_REPOS } },
    messageAnswers: ['Create'],
  });
}

// R10: the title's third action. Collapse-all is drawn and run by the host for a tree view that
// asks for it, which is why it is contributed nowhere — the manifest test pins that half. The
// other two views ask for none: the timers view is a flat list, and capacity holds one collapsible
// group, not a tree.
test('the environment view asks the host for a collapse-all and the other two do not', async () => {
  const harness = await startHarness();
  try {
    assert.strictEqual(viewOf(harness, ENVIRONMENTS_VIEW_ID).options.showCollapseAll, true);
    assert.strictEqual(viewOf(harness, TIMERS_VIEW_ID).options.showCollapseAll, undefined);
    assert.strictEqual(capacityView(harness).options.showCollapseAll, undefined);
  } finally {
    await harness.close();
  }
});

// R30: the picker opens on the controller's own MRU. Every row is `alwaysShow` — the controller
// ranked the answer and the QuickPick must not run a second match over it.
test('creating opens a picker on the controller recents', async () => {
  const harness = await creatingHarness();
  try {
    const pressed = harness.invoke(CREATE_ENVIRONMENT_COMMAND_ID);
    const picker = await openedPicker(harness);
    await pickerSettled(harness, picker);

    assert.strictEqual(picker.title, 'Create an environment');
    assert.strictEqual(picker.ignoreFocusOut, true, 'a window switch would dismiss the picker');
    assert.deepStrictEqual(picker.visibility, [true]);
    assert.deepStrictEqual(pickerRows(picker), [
      { label: 'KubeCoderApp/KubeCoder', alwaysShow: true, repo: 'KubeCoderApp/KubeCoder' },
      { label: 'pvginkel/DesignAssistant', alwaysShow: true, repo: 'pvginkel/DesignAssistant' },
    ]);
    // The spinner ran while the read was in flight and got out of the way when it landed.
    assert.deepStrictEqual(picker.busyStates, [true, false]);

    picker.hide();
    await pressed;
  } finally {
    await harness.close();
  }
});

// Typing refines through the controller's fuzzy search (D076), which is the only thing that
// matches: the extension sends the text and renders what comes back.
test('typing in the picker searches the controller', async () => {
  const harness = await creatingHarness();
  try {
    const pressed = harness.invoke(CREATE_ENVIRONMENT_COMMAND_ID);
    const picker = await openedPicker(harness);
    await pickerSettled(harness, picker);

    picker.type('design');
    await waitFor(() => asked(harness, '/repos?q=design') === 1, 'the search to be issued');

    picker.hide();
    await pressed;
  } finally {
    await harness.close();
  }
});

// The whole verb: pick, confirm in a modal, post. The confirmation names the exact reference the
// controller will be given, and the request carries that reference and nothing else.
test('accepting a repo confirms it in a modal and posts the reference', async () => {
  const harness = await creatingHarness();
  try {
    const pressed = harness.invoke(CREATE_ENVIRONMENT_COMMAND_ID);
    const picker = await openedPicker(harness);
    await pickerSettled(harness, picker);

    picker.accept(pickerRows(picker)[1]);
    await pressed;

    assert.deepStrictEqual(harness.host.messages, [
      {
        message: 'Create an environment for pvginkel/DesignAssistant?',
        modal: true,
        items: ['Create'],
      },
    ]);
    const posted = harness.controller.requests.filter((seen) => seen.method === 'POST');
    assert.strictEqual(posted.length, 1);
    assert.strictEqual(posted[0].url, '/environments');
    assert.deepStrictEqual(JSON.parse(posted[0].body || ''), { repo: 'pvginkel/DesignAssistant' });
    assert.deepStrictEqual(harness.host.errors, []);
    // The picker is the host's to hold and the extension's to release.
    assert.strictEqual(picker.disposals, 1);
  } finally {
    await harness.close();
  }
});

// The environment reaches the panel the way every other move does — on the stream (R6). Nothing
// is inserted locally, so a window whose stream has not carried it yet shows no row for it.
test('a created environment reaches the tree on the stream, not by a local insert', async () => {
  const harness = await creatingHarness();
  try {
    const pressed = harness.invoke(CREATE_ENVIRONMENT_COMMAND_ID);
    const picker = await openedPicker(harness);
    await pickerSettled(harness, picker);
    picker.accept(pickerRows(picker)[0]);
    await pressed;
    await settle();

    assert.deepStrictEqual(await labels(harness), []);

    harness.controller.stream.push('state', snapshot('env-new', { name: 'new-one' }));
    await labelsSettle(harness, ['new-one']);
  } finally {
    await harness.close();
  }
});

// A dismissed confirmation creates nothing. The modal is where a create is committed, so backing
// out of it is a create that never happened.
test('a dismissed confirmation creates nothing', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    routes: { '/repos/recent': { status: 200, body: RECENT_REPOS } },
    messageAnswers: [undefined],
  });
  try {
    const pressed = harness.invoke(CREATE_ENVIRONMENT_COMMAND_ID);
    const picker = await openedPicker(harness);
    await pickerSettled(harness, picker);

    picker.accept(pickerRows(picker)[0]);
    await pressed;

    assert.strictEqual(harness.host.messages.length, 1);
    assert.deepStrictEqual(
      harness.controller.requests.filter((seen) => seen.method === 'POST'),
      []
    );
  } finally {
    await harness.close();
  }
});

// A dismissed picker never reaches the confirmation at all.
test('a dismissed picker creates nothing', async () => {
  const harness = await creatingHarness();
  try {
    const pressed = harness.invoke(CREATE_ENVIRONMENT_COMMAND_ID);
    const picker = await openedPicker(harness);
    await pickerSettled(harness, picker);

    picker.hide();
    await pressed;

    assert.deepStrictEqual(harness.host.messages, []);
    assert.deepStrictEqual(
      harness.controller.requests.filter((seen) => seen.method === 'POST'),
      []
    );
    assert.strictEqual(picker.disposals, 1);
  } finally {
    await harness.close();
  }
});

// A notice row is not a repo: an empty answer says so in the list, and accepting it leaves the
// picker open on the row that says it rather than confirming a create of nothing.
test('accepting a notice row leaves the picker open and creates nothing', async () => {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    routes: { '/repos/recent': { status: 200, body: { items: [] } } },
    messageAnswers: ['Create'],
  });
  try {
    const pressed = harness.invoke(CREATE_ENVIRONMENT_COMMAND_ID);
    const picker = await openedPicker(harness);
    await pickerSettled(harness, picker);

    const rendered = pickerRows(picker);
    assert.strictEqual(rendered.length, 1);
    assert.strictEqual(rendered[0].repo, undefined);

    picker.accept(rendered[0]);
    await settle();
    assert.deepStrictEqual(picker.visibility, [true], 'the picker closed on a notice row');
    assert.deepStrictEqual(harness.host.messages, []);

    picker.hide();
    await pressed;
    assert.deepStrictEqual(
      harness.controller.requests.filter((seen) => seen.method === 'POST'),
      []
    );
  } finally {
    await harness.close();
  }
});

// The refusal rules are the controller's — the reference's shape, the namespace whitelist, the
// admission gate — and a refusal is reported with the document it answered with. Reporting it is
// the reply to an action the operator took, which is not the notification delivery v1 leaves out
// (R31).
test('a refused create is reported with the controller own detail', async () => {
  const harness = await creatingHarness({ status: 409, body: ADMISSION_BLOCKED });
  try {
    const pressed = harness.invoke(CREATE_ENVIRONMENT_COMMAND_ID);
    const picker = await openedPicker(harness);
    await pickerSettled(harness, picker);

    picker.accept(pickerRows(picker)[0]);
    await pressed;

    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: the environment was not created — Admission blocked — srvk8s4 has reached its' +
        ' configured maxEnvironments',
    ]);
  } finally {
    await harness.close();
  }
});

// The credential rides the create's reads and its post alike, and no part of it reaches the
// operator-facing report.
test('every call the create verb makes carries the credential and never echoes it', async () => {
  const harness = await creatingHarness({ status: 409, body: ADMISSION_BLOCKED });
  try {
    const pressed = harness.invoke(CREATE_ENVIRONMENT_COMMAND_ID);
    const picker = await openedPicker(harness);
    await pickerSettled(harness, picker);
    picker.accept(pickerRows(picker)[0]);
    await pressed;

    for (const seen of harness.controller.requests) {
      assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL, seen.url);
    }
    assert.ok(
      !JSON.stringify(harness.host.errors).includes(CREDENTIAL),
      'the credential was echoed to the operator'
    );
  } finally {
    await harness.close();
  }
});

// --- the help verb (R10) ---------------------------------------------------------------------

// A window pointed at a controller, with nothing else set up: help reads a setting and opens a
// URL, so it needs neither a credential nor a fleet behind it.
function helpHarness(controllerUrl: string, refuseOpen?: boolean): Promise<Harness> {
  return startHarness({
    settings: { [CONFIG_SECTION + '.' + CONTROLLER_URL_SETTING]: controllerUrl },
    openExternalAnswers: refuseOpen ? [false] : undefined,
  });
}

// R10: the manual is served on the controller's own origin, so the URL is composed off the
// controller setting — a window pointed elsewhere gets THAT controller's manual, which is what
// having no help-URL setting of its own buys. The trailing slash on the setting is the reader's
// (lib/controller.ts), so the composed URL carries one separator and not two.
test('help opens the manual on the controller this window talks to', async () => {
  const harness = await helpHarness('https://kubecoder.example/');
  try {
    await harness.invoke(OPEN_HELP_COMMAND_ID);

    assert.deepStrictEqual(harness.host.openedExternally, ['https://kubecoder.example/help/']);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// The one state the derivation has no answer for: a window whose controller setting was emptied
// has no origin to hang the manual off, and says so rather than opening `/help/` on nothing.
test('help with no controller configured opens nothing and says why', async () => {
  const harness = await helpHarness('   ');
  try {
    await harness.invoke(OPEN_HELP_COMMAND_ID);

    assert.deepStrictEqual(harness.host.openedExternally, []);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: could not open the manual — no controller URL is configured.',
    ]);
  } finally {
    await harness.close();
  }
});

// A desktop that would not take the URL is a failed press, and a failed press is reported — the
// button is the only place the manual's address is on screen.
test('a manual the desktop will not open is reported', async () => {
  const harness = await helpHarness('https://kubecoder.example', true);
  try {
    await harness.invoke(OPEN_HELP_COMMAND_ID);

    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: this desktop could not open https://kubecoder.example/help/.',
    ]);
  } finally {
    await harness.close();
  }
});

// ---------------------------------------------------------------------------------------------
// The environment row's verbs (R16)
// ---------------------------------------------------------------------------------------------

// A running environment whose deployment composes Samba, so the row carries the whole set.
function shareable(overrides: Partial<Environment> = {}): Environment {
  const base = snapshot('env-a', { name: 'alpha', status: 'running', ...overrides });
  return {
    ...base,
    capabilities: { ...base.capabilities, samba: { enabled: true } },
  };
}

// A window holding one environment, seeded off the fleet read.
async function fleetHarness(
  fleet: Environment[],
  options?: {
    controller?: { status: number; body: unknown };
    warningAnswers?: Array<string | undefined>;
    inputBoxAnswers?: Array<string | undefined>;
    openExternalAnswers?: boolean[];
    platform?: NodeJS.Platform;
    settings?: Record<string, unknown>;
    shareCheckExit?: number;
    shareCheckStartError?: string;
    holdShareCheck?: boolean;
    quickPickAnswers?: Array<number | undefined>;
  }
): Promise<Harness> {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    routes: { '/environments': { status: 200, body: { items: fleet } } },
    controller: (options && options.controller) || { status: 202, body: fleet[0] },
    warningAnswers: options && options.warningAnswers,
    inputBoxAnswers: options && options.inputBoxAnswers,
    quickPickAnswers: options && options.quickPickAnswers,
    openExternalAnswers: options && options.openExternalAnswers,
    platform: options && options.platform,
    settings: options && options.settings,
    shareCheckExit: options && options.shareCheckExit,
    shareCheckStartError: options && options.shareCheckStartError,
    holdShareCheck: options && options.holdShareCheck,
  });
  await seeded(harness);
  return harness;
}

// The verb calls the window made, in order. The seed and the stream dial are neither.
function verbCalls(harness: Harness): Array<{ method?: string; url?: string; body?: string }> {
  return harness.controller.requests
    .filter((seen) => seen.url !== '/stream' && seen.url !== '/environments')
    .map((seen) => ({ method: seen.method, url: seen.url, body: seen.body }));
}

// Polls the row's `contextValue` until it is the one expected. The row follows the environment,
// and the environment moves on the stream, so what a press is checked against is what the row said
// at the moment it was rendered.
async function contextSettle(harness: Harness, envId: string, expected: string): Promise<void> {
  const deadline = Date.now() + 2000;
  for (;;) {
    const item = (await provider(harness).getTreeItem(
      environmentRow(harness, envId)
    )) as unknown as FakeTreeItem;
    if (item.contextValue === expected) {
      return;
    }
    if (Date.now() > deadline) {
      assert.strictEqual(item.contextValue, expected);
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

// Waits for the window's one environment to stop, which takes it out of the default list, and
// shows the hidden list it moved to: what its row offers once the stopped state has been folded in
// is read there.
async function stoppedSettle(harness: Harness, envId: string): Promise<void> {
  await rowsSettle(harness, 0);
  await showHidden(harness);
  await contextSettle(harness, envId, ENVIRONMENT_ROW_CONTEXT + ' start reset delete rename');
}

// The context menu's tail on a `running` row: Restart, Delete and Rename, the gate reading that
// status (lib/env-actions.ts). Every row value written out below with `stop` in it is a running
// row, so each ends with this.
const RUNNING_MENU = ' restart delete rename';

// R16: which buttons the host draws is a function of the row's `contextValue`, and the kind marker
// leading it is what keeps an environment's buttons off the session rows beneath it.
test('an environment row addresses its verbs and its children do not', async () => {
  const harness = await fleetHarness([shareable()]);
  try {
    const [row] = await items(harness);
    assert.strictEqual(
      row.contextValue,
      ENVIRONMENT_ROW_CONTEXT + ' stop ' + CREATE_SESSION_TOKEN + ' samba' + RUNNING_MENU
    );

    await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
    const children = await childItems(harness, environmentRow(harness, 'env-a'));
    assert.strictEqual(children.length, 2);
    // Each child leads with its own kind marker and carries its own verbs behind it. This window
    // is attached to nothing, so neither offers the arrow.
    for (const child of children) {
      assert.strictEqual(child.contextValue, SESSION_ROW_CONTEXT + ' ' + SESSION_STOP_TOKEN);
    }
  } finally {
    await harness.close();
  }
});

// The slot follows the status: a stopped row offers Start, a running one Stop, and an errored one
// Retry and Kill together.
test('the row addresses the lifecycle verb its status offers', async () => {
  const harness = await fleetHarness([
    snapshot('env-a', { name: 'alpha', status: 'stopped' }),
    snapshot('env-b', { name: 'bravo', status: 'error' }),
    snapshot('env-c', { name: 'charlie', status: 'deleting' }),
  ]);
  try {
    assert.deepStrictEqual(
      (await items(harness)).map((row) => row.contextValue),
      [ENVIRONMENT_ROW_CONTEXT + ' retry kill delete rename', ENVIRONMENT_ROW_CONTEXT + ' delete']
    );
    // The stopped one is cleanly stopped, so its row is in the hidden list.
    await showHidden(harness);
    assert.deepStrictEqual(
      (await items(harness)).map((row) => row.contextValue),
      [ENVIRONMENT_ROW_CONTEXT + ' start reset delete rename']
    );
  } finally {
    await harness.close();
  }
});

// Start and Stop go straight through: neither is destructive and neither confirms
// (vscode-desktop/docs/row-actions.md).
test('start and stop post their route with no confirmation', async () => {
  const harness = await fleetHarness([snapshot('env-a', { name: 'alpha', status: 'stopped' })]);
  try {
    await showHidden(harness);
    await harness.invoke(START_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(verbCalls(harness), [
      { method: 'POST', url: '/environments/env-a/start', body: undefined },
    ]);
    assert.deepStrictEqual(harness.host.warnings, []);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }

  const running = await fleetHarness([shareable()]);
  try {
    await running.invoke(STOP_ENVIRONMENT_COMMAND_ID, environmentRow(running, 'env-a'));

    assert.deepStrictEqual(verbCalls(running), [
      { method: 'POST', url: '/environments/env-a/stop', body: undefined },
    ]);
    assert.deepStrictEqual(running.host.warnings, []);
  } finally {
    await running.close();
  }
});

// R16: Retry is a LABEL, not a route. The controller has none — an errored environment is
// recovered with `/start` — and the bot's Retry posts exactly that.
test('retry posts start, the same call the start button makes', async () => {
  const harness = await fleetHarness([snapshot('env-a', { name: 'alpha', status: 'error' })]);
  try {
    await harness.invoke(RETRY_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(verbCalls(harness), [
      { method: 'POST', url: '/environments/env-a/start', body: undefined },
    ]);
    assert.deepStrictEqual(harness.host.warnings, []);
  } finally {
    await harness.close();
  }
});

// Kill force-removes the pod at zero grace, so it is gated like the overflow's three rather than
// like Stop — and the dialog is modal, which is what makes it a gate rather than a notification to
// look away from.
test('kill confirms in a modal before it fires', async () => {
  const harness = await fleetHarness(
    [snapshot('env-a', { name: 'alpha', status: 'stopping' })],
    { warningAnswers: ['Kill'] }
  );
  try {
    await harness.invoke(KILL_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(harness.host.warnings.length, 1);
    const raised = harness.host.warnings[0];
    assert.strictEqual(raised.message, 'Kill alpha?');
    assert.strictEqual(raised.modal, true);
    assert.deepStrictEqual(raised.items, ['Kill']);
    assert.match(raised.detail || '', /force-removed/);
    assert.deepStrictEqual(verbCalls(harness), [
      { method: 'POST', url: '/environments/env-a/kill', body: undefined },
    ]);
  } finally {
    await harness.close();
  }
});

// A dismissed confirmation destroys nothing: the modal is where the verb is committed.
test('a dismissed confirmation fires no destructive verb', async () => {
  const harness = await fleetHarness([shareable()], { warningAnswers: [undefined, undefined] });
  try {
    await harness.invoke(DELETE_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));
    await harness.invoke(RESTART_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(harness.host.warnings.length, 2);
    assert.deepStrictEqual(verbCalls(harness), []);
  } finally {
    await harness.close();
  }
});

// The context menu's three destructive verbs, each behind its own copy naming what THAT verb
// costs (bot/docs/ux/confirmations.md as the semantic reference).
test('the overflow verbs confirm and then call their own route', async () => {
  const cases: Array<{ command: string; affirmative: string; method: string; url: string }> = [
    {
      command: RESTART_ENVIRONMENT_COMMAND_ID,
      affirmative: 'Restart',
      method: 'POST',
      url: '/environments/env-a/restart',
    },
    {
      command: RESET_ENVIRONMENT_COMMAND_ID,
      affirmative: 'Reset',
      method: 'POST',
      url: '/environments/env-a/reset',
    },
    {
      command: DELETE_ENVIRONMENT_COMMAND_ID,
      affirmative: 'Delete',
      method: 'DELETE',
      url: '/environments/env-a',
    },
  ];
  for (const entry of cases) {
    const harness = await fleetHarness([shareable()], { warningAnswers: [entry.affirmative] });
    try {
      await harness.invoke(entry.command, environmentRow(harness, 'env-a'));

      assert.strictEqual(harness.host.warnings.length, 1, entry.command);
      assert.strictEqual(harness.host.warnings[0].modal, true, entry.command);
      assert.deepStrictEqual(harness.host.warnings[0].items, [entry.affirmative], entry.command);
      assert.deepStrictEqual(verbCalls(harness), [
        { method: entry.method, url: entry.url, body: undefined },
      ]);
      assert.deepStrictEqual(harness.host.errors, [], entry.command);
    } finally {
      await harness.close();
    }
  }
});

// A delete answered `not-found` did what was asked: the environment was already gone. Reporting a
// failure there would be a lie about a race the operator won.
test('a delete of an environment already gone reports nothing', async () => {
  const harness = await fleetHarness([shareable()], {
    warningAnswers: ['Delete'],
    controller: {
      status: 404,
      body: { type: 'not-found', title: 'Environment not found', status: 404 },
    },
  });
  try {
    await harness.invoke(DELETE_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(verbCalls(harness).length, 1);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// Every verb's failure reaches the operator who pressed it — the reply to an action they took,
// which is not the notification delivery v1 leaves out (R31). The controller's own document is
// what is relayed; nothing here pre-empts a refusal rule.
test('a refused verb is reported with the controller own words', async () => {
  const harness = await fleetHarness([snapshot('env-a', { name: 'alpha', status: 'stopped' })], {
    controller: {
      status: 409,
      body: {
        type: 'admission-blocked',
        title: 'Admission blocked',
        detail: 'srvk8s4 is at its environment cap',
        status: 409,
      },
    },
  });
  try {
    await showHidden(harness);
    await harness.invoke(START_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: could not start alpha — Admission blocked — srvk8s4 is at its environment cap',
    ]);
  } finally {
    await harness.close();
  }
});

// The slot's contents change under the operator's cursor as state arrives on the stream. The press
// is checked against the state the fleet holds NOW, so a Stop that lands after the environment
// already stopped says so rather than failing obscurely on the controller's 409.
test('a press the state has outrun is refused before it reaches the controller', async () => {
  const harness = await fleetHarness([shareable()]);
  try {
    const row = environmentRow(harness, 'env-a');
    harness.controller.stream.push('state', snapshot('env-a', { name: 'alpha', status: 'stopped' }));
    await stoppedSettle(harness, 'env-a');

    await harness.invoke(STOP_ENVIRONMENT_COMMAND_ID, row);

    assert.deepStrictEqual(verbCalls(harness), []);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: alpha is stopped now — Stop is no longer offered on it.',
    ]);
  } finally {
    await harness.close();
  }
});

// A row whose environment has left the fleet is an answer, not a silence.
test('a press on a row the fleet no longer holds is reported', async () => {
  const harness = await fleetHarness([shareable()]);
  try {
    const row = environmentRow(harness, 'env-a');
    harness.controller.stream.push('gone', { envId: 'env-a' });
    await labelsSettle(harness, []);

    await harness.invoke(STOP_ENVIRONMENT_COMMAND_ID, row);

    assert.deepStrictEqual(verbCalls(harness), []);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: alpha is no longer in the fleet.',
    ]);
  } finally {
    await harness.close();
  }
});

// R30: rename is an input box, seeded with the name the environment carries now, and the value
// crosses as typed — D112's three rules are the controller's and this relays a refusal rather
// than reimplementing them.
test('rename posts what was typed and relays the controller refusal', async () => {
  const harness = await fleetHarness([shareable()], {
    inputBoxAnswers: ['bravo'],
    controller: {
      status: 409,
      body: {
        type: 'name-conflict',
        title: 'Name already in use',
        detail: 'bravo is another environment display name',
        status: 409,
      },
    },
  });
  try {
    await harness.invoke(RENAME_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(harness.host.inputBoxes.length, 1);
    assert.strictEqual(harness.host.inputBoxes[0].value, 'alpha');
    assert.deepStrictEqual(verbCalls(harness), [
      {
        method: 'POST',
        url: '/environments/env-a/rename',
        body: JSON.stringify({ name: 'bravo' }),
      },
    ]);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: could not rename alpha — Name already in use — bravo is another environment' +
        ' display name',
    ]);
    // A rename is metadata and is not gated: nothing was confirmed on the way.
    assert.deepStrictEqual(harness.host.warnings, []);
  } finally {
    await harness.close();
  }
});

// An EMPTY box is the contract's own way to clear the name; a DISMISSED box renames nothing.
test('an emptied name is sent as a clear and a dismissed box sends nothing', async () => {
  const harness = await fleetHarness([shareable()], { inputBoxAnswers: [''] });
  try {
    await harness.invoke(RENAME_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(verbCalls(harness), [
      { method: 'POST', url: '/environments/env-a/rename', body: JSON.stringify({ name: '' }) },
    ]);
  } finally {
    await harness.close();
  }

  const dismissed = await fleetHarness([shareable()]);
  try {
    await dismissed.invoke(RENAME_ENVIRONMENT_COMMAND_ID, environmentRow(dismissed, 'env-a'));

    assert.deepStrictEqual(verbCalls(dismissed), []);
  } finally {
    await dismissed.close();
  }
});

// R16: off Windows the folder button hands the share to the desktop's own URL handler, where gvfs
// and KIO prompt for the account. The platform is the harness's, not the runner's — the suite runs
// headless on Linux and both branches are asserted wherever it runs. What the operating system
// then does with the URL is not reachable from a headless run (R44).
test('the folder button opens the share over the desktop URL handler', async () => {
  const harness = await fleetHarness([shareable()], { platform: 'linux' });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_FILES_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(harness.host.openedExternally, ['smb://env-a.home/work']);
    assert.deepStrictEqual(harness.shareCheck.runs, []);
    assert.deepStrictEqual(verbCalls(harness), []);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// #829: on Windows the share is checked by running Windows' OWN `dir` of the UNC path, before
// anything is opened — the extension host cannot read that path itself, so the check leaves the
// process. Exit 0 is the whole of "reachable", and the share then opens through the same opener
// Linux's URL goes through. A share that answers promptly draws nothing on screen — the notice
// belongs to a wait, not to a press. What the operating system then does with the URL is the
// operator's check on a real Windows machine (R44).
test('the folder button checks the share with cmd and opens it on Windows', async () => {
  const harness = await fleetHarness([shareable()], { platform: 'win32' });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_FILES_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(harness.shareCheck.runs, [
      {
        file: 'cmd.exe',
        args: ['/c', 'dir', '\\\\env-a.home\\work'],
        // No console window on the operator's screen, and no pipe the command's own output could
        // fill and stall the check on.
        windowsHide: true,
        stdio: 'ignore',
      },
    ]);
    assert.deepStrictEqual(harness.shareCheck.killed, []);
    assert.deepStrictEqual(harness.host.openedExternally, ['file://env-a.home/work']);
    assert.deepStrictEqual(harness.host.progresses, []);
    assert.deepStrictEqual(harness.host.warnings, []);
    assert.deepStrictEqual(verbCalls(harness), []);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// A check that failed opens NOTHING: the opener is what swallowed the failure in #751, so the
// operator gets the path and the route that works by hand instead. The message carries no token of
// its own — every non-zero exit reads the same — and the button puts the path on the clipboard.
test('a share the check could not reach is instructed, not opened', async () => {
  const harness = await fleetHarness([shareable()], {
    platform: 'win32',
    shareCheckExit: 1,
    warningAnswers: ['Copy path'],
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_FILES_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(harness.host.openedExternally, []);
    assert.deepStrictEqual(harness.host.errors, []);
    assert.deepStrictEqual(harness.host.warnings, [
      {
        message:
          'KubeCoder: could not reach \\\\env-a.home\\work. Open Explorer and paste the path into' +
          ' its address bar.',
        modal: false,
        detail: undefined,
        items: ['Copy path'],
      },
    ]);
    assert.deepStrictEqual(harness.host.clipboardWrites, ['\\\\env-a.home\\work']);
  } finally {
    await harness.close();
  }
});

// A command that could not be STARTED is a failure like any other: the press instructs over the
// same message and settles, rather than leaving the press unresolved.
test('a check that could not be started instructs like any other failure', async () => {
  const harness = await fleetHarness([shareable()], {
    platform: 'win32',
    shareCheckStartError: 'spawn cmd.exe ENOENT',
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_FILES_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(harness.host.openedExternally, []);
    assert.deepStrictEqual(harness.host.errors, []);
    assert.strictEqual(
      harness.host.warnings[0].message,
      'KubeCoder: could not reach \\\\env-a.home\\work. Open Explorer and paste the path into its' +
        ' address bar.'
    );
  } finally {
    await harness.close();
  }
});

// The message is dismissible: a copy nobody asked for is not made.
test('a dismissed copy-path message copies nothing', async () => {
  const harness = await fleetHarness([shareable()], {
    platform: 'win32',
    shareCheckExit: 1,
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_FILES_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(harness.host.warnings.length, 1);
    assert.deepStrictEqual(harness.host.clipboardWrites, []);
    assert.deepStrictEqual(harness.host.openedExternally, []);
  } finally {
    await harness.close();
  }
});

// The check runs unless it is switched off. Off, the press hands the share straight to the opener:
// nothing is spawned, nothing is drawn and nothing can refuse it — which is the point, for an
// operator who has aligned their own Windows credentials with the share's. The switch defaults ON,
// which every other Windows test here asserts by naming no setting at all.
test('the share check has an off switch that opens the share directly', async () => {
  for (const on of [true, false]) {
    const harness = await fleetHarness([shareable()], {
      platform: 'win32',
      settings: { [CONFIG_SECTION + '.' + PROBE_SHARE_BEFORE_OPEN_SETTING]: on },
      // A check this share would fail, so the two arms cannot be confused: on, the press instructs;
      // off, the share opens anyway because nothing ran.
      shareCheckExit: 1,
    });
    try {
      await harness.invoke(OPEN_ENVIRONMENT_FILES_COMMAND_ID, environmentRow(harness, 'env-a'));

      assert.strictEqual(harness.shareCheck.runs.length, on ? 1 : 0, String(on));
      assert.deepStrictEqual(
        harness.host.openedExternally,
        on ? [] : ['file://env-a.home/work'],
        String(on)
      );
      assert.strictEqual(harness.host.warnings.length, on ? 1 : 0, String(on));
      assert.deepStrictEqual(harness.host.progresses, []);
    } finally {
      await harness.close();
    }
  }
});

// The wait is visible and interruptible from two seconds in, and a share that answers while the
// notice is up opens as if it had answered at once — the notice is a wait, never a verdict.
test('a slow check raises a cancellable notice and still opens the share', async () => {
  const harness = await fleetHarness([shareable()], {
    platform: 'win32',
    holdShareCheck: true,
  });
  try {
    const pressed = harness.invoke(
      OPEN_ENVIRONMENT_FILES_COMMAND_ID,
      environmentRow(harness, 'env-a')
    );
    await settle();
    assert.strictEqual(harness.host.progresses.length, 0, 'a wait shorter than the notice draws it');

    await harness.clock.advance(SHARE_PROBE_NOTICE_MS);

    assert.strictEqual(harness.host.progresses.length, 1);
    assert.strictEqual(harness.host.progresses[0].cancellable, true);
    assert.match(harness.host.progresses[0].title || '', /connecting to \\\\env-a\.home\\work/);

    harness.shareCheck.answer(0);
    await pressed;

    assert.deepStrictEqual(harness.host.openedExternally, ['file://env-a.home/work']);
    assert.deepStrictEqual(harness.host.warnings, []);
    assert.deepStrictEqual(harness.shareCheck.killed, [], 'a check that answered was not killed');
    assert.strictEqual(harness.clock.pending(), 0);
  } finally {
    await harness.close();
  }
});

// The ceiling ends a wait nobody is watching, and it says so rather than blaming the share: nothing
// refused, the share simply never answered. The command is KILLED on the way out, so no work of an
// abandoned press outlives it.
test('a check that never answers is killed at the ceiling, with the path to copy', async () => {
  const harness = await fleetHarness([shareable()], {
    platform: 'win32',
    holdShareCheck: true,
  });
  try {
    const pressed = harness.invoke(
      OPEN_ENVIRONMENT_FILES_COMMAND_ID,
      environmentRow(harness, 'env-a')
    );
    await settle();
    await harness.clock.advance(SHARE_PROBE_CEILING_MS);
    await pressed;

    assert.deepStrictEqual(harness.shareCheck.killed, harness.shareCheck.runs);
    assert.deepStrictEqual(harness.host.openedExternally, []);
    assert.strictEqual(
      harness.host.warnings[0].message,
      'KubeCoder: could not reach \\\\env-a.home\\work — no answer within 60 seconds. Open' +
        ' Explorer and paste the path into its address bar.'
    );
    assert.deepStrictEqual(harness.host.warnings[0].items, ['Copy path']);
    assert.strictEqual(harness.clock.pending(), 0);
  } finally {
    await harness.close();
  }
});

// Cancel ends the press, not just the notice: the command is killed and its answer is dropped, so a
// share that turns up afterwards opens nothing.
test('a cancelled wait kills the check and opens nothing when the share answers later', async () => {
  const harness = await fleetHarness([shareable()], {
    platform: 'win32',
    holdShareCheck: true,
  });
  try {
    const pressed = harness.invoke(
      OPEN_ENVIRONMENT_FILES_COMMAND_ID,
      environmentRow(harness, 'env-a')
    );
    await settle();
    await harness.clock.advance(SHARE_PROBE_NOTICE_MS);
    harness.host.progresses[0].cancel();
    await pressed;

    assert.deepStrictEqual(harness.shareCheck.killed, harness.shareCheck.runs);
    assert.strictEqual(
      harness.host.warnings[0].message,
      'KubeCoder: stopped waiting for \\\\env-a.home\\work — it was still connecting. Open' +
        ' Explorer and paste the path into its address bar.'
    );
    assert.deepStrictEqual(harness.host.openedExternally, []);

    harness.shareCheck.answer(0);
    await settle();

    assert.deepStrictEqual(harness.host.openedExternally, []);
    assert.strictEqual(harness.clock.pending(), 0);
  } finally {
    await harness.close();
  }
});

// A desktop that would not take the URL is a failed press, and a failed press is reported.
test('a share the desktop will not open is reported', async () => {
  const harness = await fleetHarness([shareable()], {
    platform: 'linux',
    openExternalAnswers: [false],
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_FILES_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(harness.host.errors.length, 1);
    assert.match(harness.host.errors[0], /env-a\.home\/work/);
  } finally {
    await harness.close();
  }
});

// The share's gates are the hover's: an environment that has left `running` has no share, so the
// button is off the row — and a press that outran the state opens nothing, on either platform.
test('a share press the state has outrun opens nothing', async () => {
  for (const platform of ['linux', 'win32'] as NodeJS.Platform[]) {
    const harness = await fleetHarness([shareable()], { platform });
    try {
      const row = environmentRow(harness, 'env-a');
      harness.controller.stream.push('state', { ...shareable(), status: 'stopped' });
      await stoppedSettle(harness, 'env-a');

      await harness.invoke(OPEN_ENVIRONMENT_FILES_COMMAND_ID, row);
      await settle();

      assert.deepStrictEqual(harness.host.openedExternally, [], platform);
      assert.deepStrictEqual(harness.shareCheck.runs, [], platform);
      assert.deepStrictEqual(harness.host.errors, [
        'KubeCoder: alpha is stopped now — its file share is no longer offered.',
      ]);
    } finally {
      await harness.close();
    }
  }
});

// Every verb goes through the one call seam, so each carries the credential as a bearer and none
// of them ever echoes it back to the operator.
test('every row verb carries the credential and never echoes it', async () => {
  const harness = await fleetHarness([snapshot('env-a', { name: 'alpha', status: 'stopped' })], {
    controller: { status: 500, body: 'not a problem document' },
  });
  try {
    await showHidden(harness);
    await harness.invoke(START_ENVIRONMENT_COMMAND_ID, environmentRow(harness, 'env-a'));

    for (const seen of harness.controller.requests) {
      assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL, seen.url);
    }
    assert.strictEqual(harness.host.errors.length, 1);
    assert.ok(!harness.host.errors[0].includes(CREDENTIAL), 'the credential was echoed');
  } finally {
    await harness.close();
  }
});

// ---------------------------------------------------------------------------------------------
// Opening an environment, and the window's own attachment (R15, R17-R23, R40)
// ---------------------------------------------------------------------------------------------

// The two deep links the controller redirects to, verbatim in shape: `windowId=_blank` and all
// (controller/src/kubecoder_controller/store.py, worker/internal/capability/codetunnel.go).
const SSH_DEEP_LINK =
  'vscode://vscode-remote/ssh-remote+ubuntu@env-a.home/work/proj?windowId=_blank';
const TUNNEL_DEEP_LINK =
  'vscode://vscode-remote/tunnel+kubecoder-a1b2c3/work/proj?windowId=_blank';

const SSH_OPEN_PATH = '/environments/env-a/ssh/open';
const TUNNEL_OPEN_PATH = '/environments/env-a/tunnel/open';

// An environment on a deployment that composes both transports, so its row carries all four open
// buttons — the rare row, and the one every rule below is easiest to read on.
function connectable(envId = 'env-a', overrides: Partial<Environment> = {}): Environment {
  const base = snapshot(envId, { name: envId, status: 'running', ...overrides });
  return {
    ...base,
    capabilities: {
      ...base.capabilities,
      sshd: { enabled: true, state: 'running' },
      codeTunnel: { enabled: true, state: 'active' },
      ...(overrides.capabilities || {}),
    },
  };
}

// The re-renders the environment view asked the host for, counted from now. A row is a function of
// more than the fleet — a visibility setting and this window's attachment both change what it
// offers with nothing on the stream behind them — so a change to either has to fire this, or the
// host goes on drawing the row it already has.
function renderCount(harness: Harness): () => number {
  let fires = 0;
  const changed = provider(harness).onDidChangeTreeData;
  assert.ok(changed !== undefined, 'the view fires no change event');
  changed(() => {
    fires += 1;
  });
  return () => fires;
}

// A window holding a fleet, with the two open routes answering their redirects.
async function openHarness(
  fleet: Environment[],
  options?: {
    workspaceAuthority?: string;
    settings?: Record<string, unknown>;
    routes?: Record<string, FakeRoute>;
    quickPickAnswers?: Array<number | undefined>;
  }
): Promise<Harness> {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    workspaceAuthority: options && options.workspaceAuthority,
    settings: options && options.settings,
    quickPickAnswers: options && options.quickPickAnswers,
    routes: {
      '/environments': { status: 200, body: { items: fleet } },
      [SSH_OPEN_PATH]: { status: 307, body: '', headers: { location: SSH_DEEP_LINK } },
      [TUNNEL_OPEN_PATH]: { status: 307, body: '', headers: { location: TUNNEL_DEEP_LINK } },
      ...((options && options.routes) || {}),
    },
  });
  await seeded(harness);
  return harness;
}

// R40: the in-window half opens THIS window and the new-window half opens a new one, over one
// path and one flag. The URI is the redirect rewritten — the handler prefix becomes the scheme,
// the relative path gets its slash back and `windowId=_blank` goes, because that query is exactly
// what would force a new window on the in-window half.
test('the ssh pair opens the folder the redirect names, here and in a new window', async () => {
  const harness = await openHarness([connectable()]);
  try {
    await harness.invoke(OPEN_ENVIRONMENT_SSH_COMMAND_ID, environmentRow(harness, 'env-a'));
    await harness.invoke(
      OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
      environmentRow(harness, 'env-a')
    );

    assert.deepStrictEqual(harness.host.openedFolders, [
      { uri: 'vscode-remote://ssh-remote+ubuntu@env-a.home/work/proj', forceNewWindow: false },
      { uri: 'vscode-remote://ssh-remote+ubuntu@env-a.home/work/proj', forceNewWindow: true },
    ]);
    assert.deepStrictEqual(
      harness.controller.requests.filter((seen) => seen.url === SSH_OPEN_PATH).length,
      2
    );
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// The tunnel pair reaches the same mechanism over the other route, and its authority is the
// controller-minted name the snapshot never carries — which is the whole reason the link is read
// rather than composed.
test('the tunnel pair opens the folder its own redirect names', async () => {
  const harness = await openHarness([connectable()]);
  try {
    await harness.invoke(OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID, environmentRow(harness, 'env-a'));
    await harness.invoke(
      OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
      environmentRow(harness, 'env-a')
    );

    assert.deepStrictEqual(harness.host.openedFolders, [
      { uri: 'vscode-remote://tunnel+kubecoder-a1b2c3/work/proj', forceNewWindow: false },
      { uri: 'vscode-remote://tunnel+kubecoder-a1b2c3/work/proj', forceNewWindow: true },
    ]);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// Liveness is not a visibility gate (R18), so this is where a down transport lands: both routes
// answer a bare 404 for one, and the press says so instead of failing silently.
test('a press against a transport that is not up is reported and opens nothing', async () => {
  const harness = await openHarness([connectable()], {
    routes: { [SSH_OPEN_PATH]: { status: 404, body: '' } },
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_SSH_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(harness.host.openedFolders, []);
    assert.strictEqual(harness.host.errors.length, 1);
    assert.match(harness.host.errors[0], /could not open env-a over SSH/);
    assert.match(harness.host.errors[0], /the transport is not up/);
  } finally {
    await harness.close();
  }
});

// A link in any other shape opens nothing: the rewrite is a parse over wire text, not a compose.
test('a redirect this window cannot rewrite opens nothing', async () => {
  const harness = await openHarness([connectable()], {
    routes: {
      [TUNNEL_OPEN_PATH]: {
        status: 307,
        body: '',
        headers: { location: 'https://kubecoder.home/somewhere-else' },
      },
    },
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(harness.host.openedFolders, []);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: the controller answered for env-a with a link this window cannot open.',
    ]);
  } finally {
    await harness.close();
  }
});

// The same stale-press guard every other row verb runs: the element the host hands a command is
// the row as it was RENDERED, so a row whose environment has left the fleet says so.
test('an open press on a row that has left the fleet asks the controller nothing', async () => {
  const harness = await openHarness([connectable()]);
  try {
    const row = environmentRow(harness, 'env-a');
    harness.controller.stream.push('gone', { envId: 'env-a' });
    await rowsSettle(harness, 0);

    await harness.invoke(OPEN_ENVIRONMENT_SSH_COMMAND_ID, row);

    assert.deepStrictEqual(harness.host.openedFolders, []);
    assert.deepStrictEqual(
      harness.controller.requests.filter((seen) => seen.url === SSH_OPEN_PATH),
      []
    );
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: env-a is no longer in the fleet.',
    ]);
  } finally {
    await harness.close();
  }
});

// R17/R18: the pairs are on the row iff the deployment composes them, and that is a
// deployment-wide fact — so the whole fleet gains and loses them together, never one row at a
// time.
test('the open pairs ride the deployment capability, fleet-wide', async () => {
  const harness = await openHarness([connectable('env-a'), connectable('env-b')]);
  try {
    for (const item of await items(harness)) {
      assert.strictEqual(
        item.contextValue,
        ENVIRONMENT_ROW_CONTEXT +
          ' ' +
          [SSH_OPEN_TOKEN, SSH_OPEN_NEW_TOKEN, TUNNEL_OPEN_TOKEN, TUNNEL_OPEN_NEW_TOKEN].join(' ') +
          ' stop ' +
          CREATE_SESSION_TOKEN +
          RUNNING_MENU
      );
    }
  } finally {
    await harness.close();
  }
});

// The 2026-08-31 ruling on R3, end to end: a row that is not `running` carries no open button at
// all, whatever the deployment composes — and a stream event that stops the environment takes both
// pairs off the row it already drew.
test('a row that stops loses both pairs', async () => {
  const harness = await openHarness([connectable('env-a')]);
  try {
    const [running] = await items(harness);
    assert.strictEqual(
      running.contextValue,
      ENVIRONMENT_ROW_CONTEXT +
        ' ' +
        [SSH_OPEN_TOKEN, SSH_OPEN_NEW_TOKEN, TUNNEL_OPEN_TOKEN, TUNNEL_OPEN_NEW_TOKEN].join(' ') +
        ' stop ' +
        CREATE_SESSION_TOKEN +
        RUNNING_MENU
    );

    harness.controller.stream.push('state', connectable('env-a', { status: 'stopped' }));
    await stoppedSettle(harness, 'env-a');
  } finally {
    await harness.close();
  }
});

// R19: both settings default ON — an unset one is on, which is what the manifest says — and each
// only takes its own pair away. An edit re-renders the rows: nothing on the stream announces one.
test('the two settings gate the pairs and an edit re-renders the rows', async () => {
  const harness = await openHarness([connectable()], {
    settings: { 'kubecoderDesktop.showTunnelActions': false },
  });
  try {
    const [initial] = await items(harness);
    assert.strictEqual(
      initial.contextValue,
      ENVIRONMENT_ROW_CONTEXT +
        ' ' +
        [SSH_OPEN_TOKEN, SSH_OPEN_NEW_TOKEN].join(' ') +
        ' stop ' +
        CREATE_SESSION_TOKEN +
        RUNNING_MENU
    );

    const renders = renderCount(harness);
    harness.host.changeSetting('kubecoderDesktop.showSshActions', false);
    assert.strictEqual(renders(), 1, 'an edited setting did not re-render the view');
    const [none] = await items(harness);
    assert.strictEqual(
      none.contextValue,
      ENVIRONMENT_ROW_CONTEXT + ' stop ' + CREATE_SESSION_TOKEN + RUNNING_MENU
    );

    harness.host.changeSetting('kubecoderDesktop.showTunnelActions', true);
    const [tunnelOnly] = await items(harness);
    assert.strictEqual(
      tunnelOnly.contextValue,
      ENVIRONMENT_ROW_CONTEXT +
        ' ' +
        [TUNNEL_OPEN_TOKEN, TUNNEL_OPEN_NEW_TOKEN].join(' ') +
        ' stop ' +
        CREATE_SESSION_TOKEN +
        RUNNING_MENU
    );
  } finally {
    await harness.close();
  }
});

// R15/R22, resolved the way the 2026-08-28 ruling says: off the workspace folder's AUTHORITY,
// matched against the snapshot. The marked row is the one the authority names — not every row of
// a remote window — and it loses the SSH pair alone.
test('an ssh window marks the environment its authority names and drops that pair', async () => {
  const harness = await openHarness([connectable('env-a'), connectable('env-b')], {
    workspaceAuthority: 'ssh-remote+ubuntu@env-b.home',
  });
  try {
    await waitFor(
      () => decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-b') !== undefined,
      'the attachment to resolve'
    );

    // The attachment settles after the rows are already drawn, so it has to say so twice: the
    // decoration is re-asked for that one row, and the view is re-rendered for the pair it drops.
    assert.deepStrictEqual(harness.host.decorationProviders[0].refreshes, [
      [ENV_ROW_SCHEME + ':/env-b'],
    ]);

    // And says so once: the environment behind an authority does not change while the window is
    // open, so a moving fleet must not re-decorate the same row on every frame.
    harness.controller.stream.push('state', connectable('env-a', { name: 'renamed' }));
    await labelsSettle(harness, ['env-b', 'renamed']);
    assert.strictEqual(harness.host.decorationProviders[0].refreshes.length, 1);

    const decoration = decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-b');
    assert.ok(decoration !== undefined);
    assert.ok((decoration.badge || '') !== '', 'the marked row carries no badge');
    assert.ok(decoration.color !== undefined, 'the marked row carries no colour');
    assert.strictEqual(decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-a'), undefined);

    const rendered = await items(harness);
    const attachedRow = rendered.find((item) => item.id === 'env-b');
    const otherRow = rendered.find((item) => item.id === 'env-a');
    assert.strictEqual(
      attachedRow && attachedRow.contextValue,
      ENVIRONMENT_ROW_CONTEXT +
        ' ' +
        [TUNNEL_OPEN_TOKEN, TUNNEL_OPEN_NEW_TOKEN].join(' ') +
        ' stop ' +
        CREATE_SESSION_TOKEN +
        RUNNING_MENU
    );
    assert.strictEqual(
      otherRow && otherRow.contextValue,
      ENVIRONMENT_ROW_CONTEXT +
        ' ' +
        [SSH_OPEN_TOKEN, SSH_OPEN_NEW_TOKEN, TUNNEL_OPEN_TOKEN, TUNNEL_OPEN_NEW_TOKEN].join(' ') +
        ' stop ' +
        CREATE_SESSION_TOKEN +
        RUNNING_MENU
    );
  } finally {
    await harness.close();
  }
});

// The attachment settles AFTER the rows are drawn — the SSH match needs a snapshot to match
// against — so resolving it has to re-render the view itself. Without that the host goes on
// drawing the pair the attached row no longer offers until something else moves the fleet.
test('resolving the attachment re-renders the view', async () => {
  const harness = await openHarness([], { workspaceAuthority: 'ssh-remote+ubuntu@env-a.home' });
  try {
    const renders = renderCount(harness);
    harness.controller.stream.push('state', connectable('env-a'));
    await rowsSettle(harness, 1);
    await waitFor(
      () => decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-a') !== undefined,
      'the attachment to resolve'
    );

    // Two: the frame itself, and the attachment that frame let settle.
    assert.strictEqual(renders(), 2, 'the settled attachment did not re-render the view');
    const [row] = await items(harness);
    assert.strictEqual(
      row.contextValue,
      ENVIRONMENT_ROW_CONTEXT +
        ' ' +
        [TUNNEL_OPEN_TOKEN, TUNNEL_OPEN_NEW_TOKEN].join(' ') +
        ' stop ' +
        CREATE_SESSION_TOKEN +
        RUNNING_MENU
    );
  } finally {
    await harness.close();
  }
});

// A decoration provider is called for every resource in the workbench, so a resource that is not
// one of this extension's rows must answer nothing whatever the attachment says.
test('the decoration provider answers nothing outside its own scheme', async () => {
  const harness = await openHarness([connectable()], {
    workspaceAuthority: 'ssh-remote+ubuntu@env-a.home',
  });
  try {
    await waitFor(
      () => decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-a') !== undefined,
      'the attachment to resolve'
    );
    // A path that would recover the same id under a provider that skipped the scheme check: the
    // provider is called for every resource the workbench renders, not for this view's alone.
    assert.strictEqual(decorationFor(harness.host, 'file:///env-a'), undefined);
    assert.strictEqual(decorationFor(harness.host, 'file:///home/ubuntu/env-a'), undefined);
  } finally {
    await harness.close();
  }
});

// The tunnel authority is on no surface-① field, so it is resolved through the same 307 the open
// buttons read — over the environments whose tunnel is ACTIVE, and once per environment.
test('a tunnel window resolves through the open redirect, probing once per env', async () => {
  // The environment whose tunnel is NOT active sorts FIRST, so a probe that ignored liveness would
  // reach it before the match rather than after — the rows are ordered by the store, not by the
  // order the seed happened to list them in.
  const inactive = connectable('env-0', {
    capabilities: {
      ...connectable('env-0').capabilities,
      codeTunnel: { enabled: true, state: 'inactive' },
    },
  });
  const harness = await openHarness([inactive, connectable('env-a')], {
    workspaceAuthority: 'tunnel+kubecoder-a1b2c3',
  });
  try {
    await waitFor(
      () => decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-a') !== undefined,
      'the tunnel attachment to resolve'
    );

    // The environment whose tunnel is not active was never asked about.
    assert.deepStrictEqual(
      harness.controller.requests.filter((seen) => seen.url === '/environments/env-0/tunnel/open'),
      []
    );
    assert.strictEqual(decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-0'), undefined);

    const asks = asked(harness, TUNNEL_OPEN_PATH);
    // A settled attachment stops looking: further fleet changes cost no further reads. The frame
    // is waited out by what it renames, so the fold it drives has certainly run first.
    harness.controller.stream.push('state', connectable('env-a', { name: 'renamed' }));
    await labelsSettle(harness, ['env-0', 'renamed']);
    await settle();
    assert.strictEqual(asked(harness, TUNNEL_OPEN_PATH), asks);

    const attachedRow = (await items(harness)).find((item) => item.id === 'env-a');
    assert.strictEqual(
      attachedRow && attachedRow.contextValue,
      ENVIRONMENT_ROW_CONTEXT +
        ' ' +
        [SSH_OPEN_TOKEN, SSH_OPEN_NEW_TOKEN].join(' ') +
        ' stop ' +
        CREATE_SESSION_TOKEN +
        RUNNING_MENU
    );
  } finally {
    await harness.close();
  }
});

// A `tunnel+` window whose authority matches nothing never settles, so the probe has to remember
// what it already asked: without that, every frame would cost one redirect read per active tunnel
// in the fleet, and nothing announces a session or a tunnel to bound it.
test('a tunnel probe that was answered is not repeated on the next frame', async () => {
  const harness = await openHarness([connectable('env-a')], {
    workspaceAuthority: 'tunnel+kubecoder-somewhere-else',
  });
  try {
    await waitFor(() => asked(harness, TUNNEL_OPEN_PATH) === 1, 'the first probe');

    // The frame is waited out by what it renames, so the fold it drives has certainly run — and
    // then a full round trip against the same controller, so any probe that fold issued has
    // certainly reached it.
    harness.controller.stream.push('state', connectable('env-a', { name: 'renamed' }));
    await labelsSettle(harness, ['renamed']);
    await harness.invoke(OPEN_ENVIRONMENT_SSH_COMMAND_ID, environmentRow(harness, 'env-a'));
    await settle();

    assert.strictEqual(asked(harness, TUNNEL_OPEN_PATH), 1);
    assert.strictEqual(decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-a'), undefined);
  } finally {
    await harness.close();
  }
});

// A window with no folder open, and one whose authority matches no environment, are both NOT
// attached — which is the right answer, and the failure the 2026-08-28 ruling exists to prevent:
// keying on "this is a remote window" would mark a row on every one of them.
test('a window with no folder and an unmatched authority mark nothing', async () => {
  const detached = await openHarness([connectable('env-a')]);
  try {
    await settle();
    assert.strictEqual(decorationFor(detached.host, ENV_ROW_SCHEME + ':/env-a'), undefined);
    assert.deepStrictEqual(
      detached.controller.requests.filter((seen) => seen.url === TUNNEL_OPEN_PATH),
      []
    );
  } finally {
    await detached.close();
  }

  const elsewhere = await openHarness([connectable('env-a')], {
    workspaceAuthority: 'ssh-remote+ubuntu@somewhere-else.home',
  });
  try {
    await settle();
    assert.strictEqual(decorationFor(elsewhere.host, ENV_ROW_SCHEME + ':/env-a'), undefined);
    const [row] = await items(elsewhere);
    assert.strictEqual(
      row.contextValue,
      ENVIRONMENT_ROW_CONTEXT +
        ' ' +
        [SSH_OPEN_TOKEN, SSH_OPEN_NEW_TOKEN, TUNNEL_OPEN_TOKEN, TUNNEL_OPEN_NEW_TOKEN].join(' ') +
        ' stop ' +
        CREATE_SESSION_TOKEN +
        RUNNING_MENU
    );
  } finally {
    await elsewhere.close();
  }
});

// Both open routes are unauthenticated at the controller, and this client presents the credential
// on them anyway — one seam for every call — while nothing it reports back carries it.
test('an open press carries the credential and never echoes it', async () => {
  const harness = await openHarness([connectable()], {
    routes: { [SSH_OPEN_PATH]: { status: 404, body: '' } },
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_SSH_COMMAND_ID, environmentRow(harness, 'env-a'));

    for (const seen of harness.controller.requests) {
      assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL, seen.url);
    }
    assert.strictEqual(harness.host.errors.length, 1);
    assert.ok(!harness.host.errors[0].includes(CREDENTIAL), 'the credential was echoed');
  } finally {
    await harness.close();
  }
});

// ---------------------------------------------------------------------------------------------
// P10 — the tunnel start flow (R20). The row shows nothing of it: both pairs read as "open this
// environment here / in a new window", and everything below sits behind the tunnel pair's press.
// ---------------------------------------------------------------------------------------------

const TUNNEL_PATH = '/environments/env-a/tunnel';

// An environment whose tunnel is composed but not up — the case the flow exists for.
function tunnelDown(envId = 'env-a'): Environment {
  const base = connectable(envId);
  return {
    ...base,
    capabilities: { ...base.capabilities, codeTunnel: { enabled: true, state: 'inactive' } },
  };
}

function askedWith(harness: Harness, method: string, url: string): number {
  return harness.controller.requests.filter(
    (seen) => seen.url === url && seen.method === method
  ).length;
}

// R18: liveness is what these buttons ACT on, never a gate on which of them are drawn — so a
// tunnel already up is opened exactly as it was before this phase, with no start and no
// notification in the way.
test('a tunnel that is already active is opened with no start and no notification', async () => {
  // The start route answers, so a press that ran the flow anyway would be caught by the counts
  // below rather than by the poll budget it would otherwise sit out.
  const harness = await openHarness([connectable()], {
    routes: { ['POST ' + TUNNEL_PATH]: { status: 200, body: { state: 'active' } } },
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(askedWith(harness, 'POST', TUNNEL_PATH), 0);
    assert.deepStrictEqual(harness.host.progresses, []);
    assert.deepStrictEqual(harness.host.openedFolders, [
      { uri: 'vscode-remote://tunnel+kubecoder-a1b2c3/work/proj', forceNewWindow: false },
    ]);
  } finally {
    await harness.close();
  }
});

// The flow inserts AHEAD of the link read: the open route answers its bare 404 for anything but an
// active tunnel, so a press that skipped the start could only ever report a transport that is not
// up. The wait is a cancellable progress notification rather than a modal (R20).
test('a press against a tunnel that is not up starts it and then opens', async () => {
  const harness = await openHarness([tunnelDown()], {
    routes: {
      ['POST ' + TUNNEL_PATH]: { status: 200, body: { state: 'active' } },
    },
  });
  try {
    await harness.invoke(
      OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
      environmentRow(harness, 'env-a')
    );

    // In this order, which is the whole of it: the redirect is gated on an ACTIVE tunnel and
    // answers its bare 404 before there is one, so a start that ran after the read would report a
    // transport that is not up and open nothing.
    assert.deepStrictEqual(
      harness.controller.requests
        .filter((seen) => seen.url === TUNNEL_PATH || seen.url === TUNNEL_OPEN_PATH)
        .map((seen) => seen.method + ' ' + seen.url),
      ['POST ' + TUNNEL_PATH, 'GET ' + TUNNEL_OPEN_PATH]
    );
    assert.deepStrictEqual(harness.host.openedFolders, [
      { uri: 'vscode-remote://tunnel+kubecoder-a1b2c3/work/proj', forceNewWindow: true },
    ]);
    assert.strictEqual(harness.host.progresses.length, 1);
    const progress = harness.host.progresses[0];
    assert.strictEqual(progress.cancellable, true, 'the wait was not cancellable');
    assert.strictEqual(progress.location, 15, 'the wait was not raised as a notification');
    assert.match(String(progress.title), /env-a/);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// The poll: a start that answers `starting` is waited out against `GET …/tunnel` until it settles.
test('a starting tunnel is polled on its own route and then opened', async () => {
  const harness = await openHarness([tunnelDown()], {
    routes: {
      ['POST ' + TUNNEL_PATH]: { status: 200, body: { state: 'starting' } },
      ['GET ' + TUNNEL_PATH]: { status: 200, body: { state: 'active' } },
    },
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(askedWith(harness, 'GET', TUNNEL_PATH), 1);
    assert.deepStrictEqual(harness.host.openedFolders, [
      { uri: 'vscode-remote://tunnel+kubecoder-a1b2c3/work/proj', forceNewWindow: false },
    ]);
    assert.deepStrictEqual(harness.host.progresses[0].messages, [
      'Starting the code tunnel…',
      'Waiting for the tunnel to come up…',
    ]);
  } finally {
    await harness.close();
  }
});

// A start the controller refuses never reaches the redirect: the operator is told what the
// controller said, in the same words a press over a down transport is reported in.
test('a start the controller refuses opens nothing and says why', async () => {
  const harness = await openHarness([tunnelDown()], {
    routes: {
      ['POST ' + TUNNEL_PATH]: {
        status: 409,
        body: {
          type: 'capability-unavailable',
          title: 'Capability unavailable',
          status: 409,
          detail: 'this environment has no code tunnel',
        },
      },
    },
  });
  try {
    await harness.invoke(OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(asked(harness, TUNNEL_OPEN_PATH), 0);
    assert.deepStrictEqual(harness.host.openedFolders, []);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: could not open env-a over the tunnel — Capability unavailable — this' +
        ' environment has no code tunnel',
    ]);
  } finally {
    await harness.close();
  }
});

// D042: the device login is one login across the whole fleet, ever. The operator gets the code in
// hand and the page opened for them, and the copy does not name the environment they pressed.
test('a login_required hands over the code and opens the sign-in page', async () => {
  const harness = await openHarness([tunnelDown()], {
    routes: {
      ['POST ' + TUNNEL_PATH]: {
        status: 200,
        body: {
          state: 'login_required',
          verificationUri: 'https://github.com/login/device',
          userCode: 'ABCD-1234',
        },
      },
    },
  });
  try {
    const pending = harness.invoke(
      OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
      environmentRow(harness, 'env-a')
    );
    await waitFor(() => harness.host.messages.length === 1, 'the device login to be surfaced');

    const [surfaced] = harness.host.messages;
    assert.ok(surfaced.message.includes('ABCD-1234'), surfaced.message);
    assert.strictEqual(surfaced.modal, false, 'the device login blocked the window');
    assert.ok(!surfaced.message.includes('env-a'), surfaced.message);
    assert.deepStrictEqual(harness.host.openedExternally, ['https://github.com/login/device']);
    assert.deepStrictEqual(harness.host.progresses[0].messages, [
      'Starting the code tunnel…',
      'Waiting for the GitHub sign-in… Enter code ABCD-1234 at https://github.com/login/device',
    ]);

    // The operator gives up on the wait. There is no stop-tunnel control (R20), so nothing is
    // stopped and nothing is said — they cancelled it and know.
    harness.host.progresses[0].cancel();
    await pending;

    assert.deepStrictEqual(harness.host.openedFolders, []);
    assert.deepStrictEqual(harness.host.errors, []);
    assert.strictEqual(askedWith(harness, 'DELETE', TUNNEL_PATH), 0);
  } finally {
    await harness.close();
  }
});

// The asymmetry lives behind the tunnel buttons alone: the SSH pair just opens, whatever the
// tunnel's state is.
test('the ssh pair never starts a tunnel', async () => {
  const harness = await openHarness([tunnelDown()]);
  try {
    await harness.invoke(OPEN_ENVIRONMENT_SSH_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(askedWith(harness, 'POST', TUNNEL_PATH), 0);
    assert.deepStrictEqual(harness.host.progresses, []);
    assert.deepStrictEqual(harness.host.openedFolders, [
      { uri: 'vscode-remote://ssh-remote+ubuntu@env-a.home/work/proj', forceNewWindow: false },
    ]);
  } finally {
    await harness.close();
  }
});

// ---------------------------------------------------------------------------------------------
// The session verbs (R24-R27)
// ---------------------------------------------------------------------------------------------

const CWDS_PATH = SESSIONS_PATH + '/cwds';
const CWDS = {
  cwds: ['DesignAssistant', 'DesignAssistant/docs'],
  configuredCwd: 'DesignAssistant',
};
const STARTED = { name: 'claude-2', state: 'running', sessionId: '' };

// A window holding one running environment, with the two session routes scripted. Every session
// verb acts on a row this fleet carries, so it is seeded the way every other row verb's is.
async function sessionHarness(options?: {
  cwds?: FakeRoute;
  controller?: FakeAnswer;
  routes?: Record<string, FakeRoute>;
  warningAnswers?: Array<string | undefined>;
  quickPickAnswers?: Array<number | undefined>;
  workspaceAuthority?: string;
}): Promise<Harness> {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    workspaceAuthority: options && options.workspaceAuthority,
    warningAnswers: options && options.warningAnswers,
    quickPickAnswers: options && options.quickPickAnswers,
    routes: {
      '/environments': { status: 200, body: RUNNING },
      [CWDS_PATH]: (options && options.cwds) || { status: 200, body: CWDS },
      ['POST ' + SESSIONS_PATH]: { status: 200, body: STARTED },
      ...((options && options.routes) || {}),
    },
    controller: (options && options.controller) || { status: 200, body: STARTED },
  });
  await rowsSettle(harness, 1);
  // The rows a session verb acts on are the pushed ones: nothing fetches a list.
  await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
  return harness;
}

// The session rows under `env-a`, as the host would hand them back to a command.
async function sessionRowsOf(harness: Harness): Promise<unknown[]> {
  return childrenOf(harness, environmentRow(harness, 'env-a'));
}

// R25/D104: the picker is over the folders the one cwds read answered with, each label a path
// verbatim — the route answers the D087 display form, so no `/work/` prefix reaches it. This
// environment's configured folder is among the candidates, so the picker lists those and no more
// (R5/V16), and the pick posts its own path.
test('create session picks a launch folder and posts it', async () => {
  const harness = await sessionHarness({ quickPickAnswers: [1] });
  try {
    await harness.invoke(CREATE_SESSION_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(harness.host.quickPickPrompts.length, 1);
    assert.deepStrictEqual(
      harness.host.quickPickPrompts[0].items.map((item) => item.label),
      ['DesignAssistant', 'DesignAssistant/docs']
    );
    assert.deepStrictEqual(
      harness.controller.requests
        .filter((seen) => seen.method === 'POST')
        .map((seen) => ({ url: seen.url, body: seen.body })),
      [{ url: SESSIONS_PATH, body: JSON.stringify({ cwd: 'DesignAssistant/docs' }) }]
    );
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// R5/V17: a configured folder the candidate list does not hold is the picker's first row, by its
// own path, and it starts there like any other row — a real `cwd` on the wire, not the body-less
// request the labelled entry used to write.
test('a configured folder outside the candidates leads the picker and posts its own path', async () => {
  const harness = await sessionHarness({
    quickPickAnswers: [0],
    cwds: {
      status: 200,
      body: { cwds: ['DesignAssistant', 'DesignAssistant/docs'], configuredCwd: 'scratch/spike' },
    },
  });
  try {
    await harness.invoke(CREATE_SESSION_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(
      harness.host.quickPickPrompts[0].items.map((item) => item.label),
      ['scratch/spike', 'DesignAssistant', 'DesignAssistant/docs']
    );
    assert.deepStrictEqual(
      harness.controller.requests
        .filter((seen) => seen.method === 'POST')
        .map((seen) => ({ url: seen.url, body: seen.body })),
      [{ url: SESSIONS_PATH, body: JSON.stringify({ cwd: 'scratch/spike' }) }]
    );
  } finally {
    await harness.close();
  }
});

// With no candidates there is nothing to choose between, so the picker is skipped and the start
// goes straight through — the bot's own rule, and what keeps an empty picker from being a dead
// end. The skip reads the CANDIDATES, not the picker's rows: the configured folder rides the same
// response and still lists nothing here. That start writes no body at all, which is the contract's
// own folder-less start; an empty object or a null `cwd` would be a different request.
test('an environment with no candidates starts with no picker', async () => {
  const harness = await sessionHarness({
    cwds: { status: 200, body: { cwds: [], configuredCwd: 'DesignAssistant' } },
  });
  try {
    await harness.invoke(CREATE_SESSION_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(harness.host.quickPickPrompts, []);
    assert.deepStrictEqual(
      harness.controller.requests
        .filter((seen) => seen.method === 'POST')
        .map((seen) => ({ url: seen.url, body: seen.body })),
      [{ url: SESSIONS_PATH, body: undefined }]
    );
  } finally {
    await harness.close();
  }
});

// A dismissed picker starts nothing: the selection is where the verb is committed.
test('a dismissed launch picker starts nothing', async () => {
  const harness = await sessionHarness();
  try {
    await harness.invoke(CREATE_SESSION_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.strictEqual(harness.host.quickPickPrompts.length, 1);
    assert.strictEqual(askedWith(harness, 'POST', SESSIONS_PATH), 0);
  } finally {
    await harness.close();
  }
});

// The candidate read and the start sit behind one gate, so a refusal on the read is one the start
// would meet too: it is reported and nothing is launched in a folder the operator never saw.
test('a refused candidate read reports and starts nothing', async () => {
  const harness = await sessionHarness({
    cwds: {
      status: 409,
      body: { type: 'conflict', title: 'Environment is not running', status: 409 },
    },
  });
  try {
    await harness.invoke(CREATE_SESSION_COMMAND_ID, environmentRow(harness, 'env-a'));

    assert.deepStrictEqual(harness.host.quickPickPrompts, []);
    assert.strictEqual(askedWith(harness, 'POST', SESSIONS_PATH), 0);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: could not start a session in alpha — Environment is not running',
    ]);
  } finally {
    await harness.close();
  }
});

// The sparkle is on a running row only, and the press is re-checked against the fleet as it
// stands: a create that lands after the environment stopped says so rather than being refused
// twice by the controller.
test('a create press the state has outrun asks the controller nothing', async () => {
  const harness = await sessionHarness();
  try {
    const row = environmentRow(harness, 'env-a');
    harness.controller.stream.push('state', snapshot('env-a', { name: 'alpha', status: 'stopped' }));
    await stoppedSettle(harness, 'env-a');

    await harness.invoke(CREATE_SESSION_COMMAND_ID, row);

    assert.strictEqual(asked(harness, CWDS_PATH), 0);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: alpha is stopped now — sessions are no longer offered on it.',
    ]);
  } finally {
    await harness.close();
  }
});

// The accepted consequence of the push: a session the operator started or stopped from the tree
// appears or disappears when its frame lands, not because the row re-fetched. Neither verb reads
// a list back, and neither edits the rows behind the controller's answer.
test('a session verb that lands moves the rows only when its frame lands', async () => {
  const harness = await sessionHarness({
    quickPickAnswers: [1],
    warningAnswers: ['Stop'],
    routes: { ['DELETE ' + SESSIONS_PATH + '/claude']: { status: 204, body: '' } },
  });
  try {
    const [first] = await sessionRowsOf(harness);
    await harness.invoke(STOP_SESSION_COMMAND_ID, first);
    await settle();

    assert.strictEqual(askedWith(harness, 'DELETE', SESSIONS_PATH + '/claude'), 1);
    assert.strictEqual(askedWith(harness, 'GET', SESSIONS_PATH), 0);
    assert.strictEqual(heldChildren(harness, 'env-a').length, 2);

    // The worker's own set is what the row follows, and it says so on the stream.
    await pushSessions(harness, 'env-a', [TWO_SESSIONS.sessions[1]]);
    assert.deepStrictEqual(
      (await childItems(harness, environmentRow(harness, 'env-a'))).map((item) => item.label),
      ['Porting the title algorithm']
    );

    await harness.invoke(CREATE_SESSION_COMMAND_ID, environmentRow(harness, 'env-a'));
    await settle();
    assert.strictEqual(askedWith(harness, 'POST', SESSIONS_PATH), 1);
    assert.strictEqual(askedWith(harness, 'GET', SESSIONS_PATH), 0);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// R24: the stop ends the session behind a modal carrying the bot's own facts, and a dismissed
// dialog ends nothing.
test('stopping a session confirms in a modal before it deletes', async () => {
  const harness = await sessionHarness({
    warningAnswers: [undefined, 'Stop'],
    routes: { ['DELETE ' + SESSIONS_PATH + '/claude']: { status: 204, body: '' } },
  });
  try {
    const [first] = await sessionRowsOf(harness);

    await harness.invoke(STOP_SESSION_COMMAND_ID, first);
    assert.strictEqual(askedWith(harness, 'DELETE', SESSIONS_PATH + '/claude'), 0);

    await harness.invoke(STOP_SESSION_COMMAND_ID, first);

    assert.strictEqual(harness.host.warnings.length, 2);
    const raised = harness.host.warnings[1];
    assert.strictEqual(raised.message, 'Stop session claude?');
    assert.strictEqual(raised.modal, true);
    assert.deepStrictEqual(raised.items, ['Stop']);
    assert.match(raised.detail || '', /removes the session and its slot/);
    assert.strictEqual(askedWith(harness, 'DELETE', SESSIONS_PATH + '/claude'), 1);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// A stop answered `not-found` did what was asked: the session was already gone. Every other
// refusal is the controller's own and is relayed.
test('a stop of a session already gone reports nothing, and a refusal is relayed', async () => {
  const gone = await sessionHarness({
    warningAnswers: ['Stop'],
    routes: {
      ['DELETE ' + SESSIONS_PATH + '/claude']: {
        status: 404,
        body: { type: 'not-found', title: 'Session not found', status: 404 },
      },
    },
  });
  try {
    const [first] = await sessionRowsOf(gone);
    await gone.invoke(STOP_SESSION_COMMAND_ID, first);

    assert.deepStrictEqual(gone.host.errors, []);
  } finally {
    await gone.close();
  }

  const refused = await sessionHarness({
    warningAnswers: ['Stop'],
    routes: {
      ['DELETE ' + SESSIONS_PATH + '/claude']: {
        status: 409,
        body: { type: 'conflict', title: 'Environment is not running', status: 409 },
      },
    },
  });
  try {
    const [first] = await sessionRowsOf(refused);
    await refused.invoke(STOP_SESSION_COMMAND_ID, first);

    assert.deepStrictEqual(refused.host.errors, [
      'KubeCoder: could not stop session claude — Environment is not running',
    ]);
  } finally {
    await refused.close();
  }
});

// R26/R27: the attach is a command the IN-POD extension contributes, invoked with the session's
// name and nothing else — no controller call, no worker call, and nothing about the tmux session
// decided here.
test('the attach invokes the in-pod command with the session name', async () => {
  const harness = await sessionHarness({ workspaceAuthority: 'ssh-remote+ubuntu@env-a.home' });
  try {
    await waitFor(
      () => decorationFor(harness.host, ENV_ROW_SCHEME + ':/env-a') !== undefined,
      'the window to resolve its attachment'
    );
    const [first] = await sessionRowsOf(harness);
    const calls = harness.controller.requests.length;

    await harness.invoke(ATTACH_SESSION_COMMAND_ID, first);

    assert.deepStrictEqual(
      harness.host.executions.filter(
        (entry) => entry.command === IN_POD_OPEN_SESSION_PANEL_COMMAND_ID
      ),
      [{ command: IN_POD_OPEN_SESSION_PANEL_COMMAND_ID, args: ['claude'] }]
    );
    assert.strictEqual(harness.controller.requests.length, calls);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// R26: the arrow is on the rows of the environment THIS window is attached to, and on no other —
// the same resolution the marker and the dropped open arrow read. A window attached to nothing
// offers it nowhere.
test('the attach arrow is offered only on the attached environment rows', async () => {
  const attached = await sessionHarness({ workspaceAuthority: 'ssh-remote+ubuntu@env-a.home' });
  try {
    await waitFor(
      () => decorationFor(attached.host, ENV_ROW_SCHEME + ':/env-a') !== undefined,
      'the window to resolve its attachment'
    );
    const rendered = await childItems(attached, environmentRow(attached, 'env-a'));
    assert.deepStrictEqual(
      rendered.map((item) => item.contextValue),
      [
        // The interactive, running session takes the arrow; the headless one never can.
        SESSION_ROW_CONTEXT + ' ' + SESSION_STOP_TOKEN + ' ' + SESSION_ATTACH_TOKEN,
        SESSION_ROW_CONTEXT + ' ' + SESSION_STOP_TOKEN,
      ]
    );
  } finally {
    await attached.close();
  }

  const elsewhere = await sessionHarness({
    workspaceAuthority: 'ssh-remote+ubuntu@somewhere-else.home',
  });
  try {
    const rendered = await childItems(elsewhere, environmentRow(elsewhere, 'env-a'));
    for (const item of rendered) {
      assert.strictEqual(item.contextValue, SESSION_ROW_CONTEXT + ' ' + SESSION_STOP_TOKEN);
    }
  } finally {
    await elsewhere.close();
  }
});

// The routing itself is what can fail: a window whose pod runs a build of the in-pod extension
// without this command rejects, and that belongs to the operator who pressed it rather than to an
// unhandled rejection.
test('a window whose pod carries no such command reports the refusal', async () => {
  const harness = await sessionHarness({ workspaceAuthority: 'ssh-remote+ubuntu@env-a.home' });
  try {
    harness.host.executionErrors.set(
      IN_POD_OPEN_SESSION_PANEL_COMMAND_ID,
      new Error("command '" + IN_POD_OPEN_SESSION_PANEL_COMMAND_ID + "' not found")
    );
    const [first] = await sessionRowsOf(harness);

    await harness.invoke(ATTACH_SESSION_COMMAND_ID, first);

    assert.deepStrictEqual(harness.host.errors, [
      "KubeCoder: could not attach session claude — command '" +
        IN_POD_OPEN_SESSION_PANEL_COMMAND_ID +
        "' not found",
    ]);
  } finally {
    await harness.close();
  }
});

// Every session call carries the credential as a bearer, and none of them ever echoes it back to
// the operator — the rule every other verb on this panel is held to.
test('every session verb carries the credential and never echoes it', async () => {
  const harness = await sessionHarness({
    quickPickAnswers: [0],
    warningAnswers: ['Stop'],
    routes: { ['DELETE ' + SESSIONS_PATH + '/claude']: { status: 204, body: '' } },
  });
  try {
    await harness.invoke(CREATE_SESSION_COMMAND_ID, environmentRow(harness, 'env-a'));
    const [first] = await sessionRowsOf(harness);
    await harness.invoke(STOP_SESSION_COMMAND_ID, first);

    const paths = [CWDS_PATH, SESSIONS_PATH, SESSIONS_PATH + '/claude'];
    for (const seen of harness.controller.requests.filter((entry) =>
      paths.includes(entry.url || '')
    )) {
      assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL, seen.url);
    }
    assert.ok(
      !JSON.stringify(harness.host.errors).includes(CREDENTIAL),
      'the credential was echoed to the operator'
    );
  } finally {
    await harness.close();
  }
});

// The self-update, as the window runs it. The published files are served by the fake controller
// here — they are static files on the same origin in the deployment too (P13) — and the one prompt
// the window raises is answered by the scripted message answers.
const INSTALL_EXTENSION_COMMAND = 'workbench.extensions.installExtension';
const RELOAD_WINDOW_COMMAND = 'workbench.action.reloadWindow';
const PUBLISHED_MANIFEST_PATH = '/desktop/latest.json';
// What the packaging script publishes the VSIX as, which is not what a window downloads it to:
// test/publish.test.ts holds this end to the script's own constant.
const PUBLISHED_VSIX_NAME = 'kubecoder-desktop.vsix';
const PUBLISHED_VSIX_PATH = '/desktop/' + PUBLISHED_VSIX_NAME;
const PUBLISHED_VSIX_BYTES = 'PK the packaged desktop extension';

function updateHarness(options: {
  installedVersion: string;
  published?: string;
  messageAnswers?: Array<string | undefined>;
  // Seeded where a test needs the panel live: the update is independent of the credential, so
  // most of these windows hold none.
  credential?: boolean;
}): Promise<Harness> {
  return startHarness({
    installedVersion: options.installedVersion,
    updateManifestPath: PUBLISHED_MANIFEST_PATH,
    messageAnswers: options.messageAnswers,
    secrets: options.credential ? { [CREDENTIAL_SECRET_KEY]: CREDENTIAL } : undefined,
    routes: {
      [PUBLISHED_MANIFEST_PATH]: {
        status: 200,
        // The manifest the packaging script writes: the version packaged, and the VSIX beside it.
        body: { version: options.published || '0.0.9', url: PUBLISHED_VSIX_NAME },
      },
      [PUBLISHED_VSIX_PATH]: { status: 200, body: PUBLISHED_VSIX_BYTES },
    },
  });
}

test('the window installs what the published manifest carries without asking first', async () => {
  const harness = await updateHarness({
    installedVersion: '0.0.7',
    messageAnswers: [RELOAD_ACTION],
  });
  try {
    await waitFor(
      () => harness.host.executions.some((entry) => entry.command === RELOAD_WINDOW_COMMAND),
      'the window to install the update and reload'
    );
    const install = harness.host.executions.find(
      (entry) => entry.command === INSTALL_EXTENSION_COMMAND
    );
    const file = path.join(harness.storageDir, vsixFileName('0.0.9'));

    // The install command is pointed at the file this window downloaded, by its own URI.
    assert.ok(install !== undefined, 'nothing was installed');
    assert.strictEqual((install.args[0] as FakeUri).fsPath, file);
    assert.strictEqual(fs.readFileSync(file, 'utf8'), PUBLISHED_VSIX_BYTES);

    // One prompt, raised after the install rather than before it, and not modal: a window that
    // asked before installing is what three open windows would raise three of.
    assert.deepStrictEqual(
      harness.host.messages.map((entry) => [entry.message, entry.modal, entry.items]),
      [[updateInstalledMessage('0.0.9'), false, [RELOAD_ACTION]]]
    );
    assert.deepStrictEqual(harness.host.errors, []);

    // Both published files are static and unauthenticated: the credential never rides on them.
    const fetches = harness.controller.requests.filter((entry) =>
      (entry.url || '').startsWith('/desktop/')
    );
    assert.deepStrictEqual(
      fetches.map((entry) => [entry.method, entry.url, entry.authorization]),
      [
        ['GET', PUBLISHED_MANIFEST_PATH, undefined],
        ['GET', PUBLISHED_VSIX_PATH, undefined],
      ]
    );
  } finally {
    await harness.close();
  }
});

// A reload the operator declines leaves a working extension on the old version: nothing is
// unloaded, the panel goes on holding the fleet, and the next check does not put the same prompt
// up again.
test('a declined reload leaves the window running the version it came up on', async () => {
  const harness = await updateHarness({
    installedVersion: '0.0.7',
    messageAnswers: [undefined],
    credential: true,
  });
  try {
    await waitFor(
      () => harness.host.messages.length === 1,
      'the window to install the update and offer a reload'
    );
    await settle();

    assert.deepStrictEqual(
      harness.host.executions.filter((entry) => entry.command === RELOAD_WINDOW_COMMAND),
      []
    );
    assert.deepStrictEqual(harness.host.errors, []);
    // The panel is still the window's: its views, its commands and its connection are untouched.
    assert.strictEqual(harness.controller.stream.holding(), 1);
    assert.strictEqual(publishedContext(harness.host, CREDENTIAL_STATE_CONTEXT_KEY), 'ready');
  } finally {
    await harness.close();
  }
});

// The version the manifest publishes is the one this window is running: there is nothing to
// install and nothing to download.
test('a published version this window already runs prompts nothing', async () => {
  const harness = await updateHarness({ installedVersion: '0.0.9' });
  try {
    await waitFor(
      () => harness.controller.requests.some((entry) => entry.url === PUBLISHED_MANIFEST_PATH),
      'the window to check the published manifest'
    );
    await settle();

    assert.deepStrictEqual(harness.host.messages, []);
    assert.deepStrictEqual(
      harness.controller.requests.filter((entry) => entry.url === PUBLISHED_VSIX_PATH),
      []
    );
  } finally {
    await harness.close();
  }
});

// R37's quiet half, through the wiring: what answers is not a version manifest at all — a captive
// portal, or anything else in front of kubecoder.home — and the operator hears nothing about it.
test('a check that finds no manifest reports nothing', async () => {
  const harness = await startHarness({
    installedVersion: '0.0.7',
    updateManifestPath: PUBLISHED_MANIFEST_PATH,
  });
  try {
    await waitFor(
      () => harness.controller.requests.some((entry) => entry.url === PUBLISHED_MANIFEST_PATH),
      'the window to check the published manifest'
    );
    await settle();

    assert.deepStrictEqual(harness.host.messages, []);
    assert.deepStrictEqual(harness.host.errors, []);
  } finally {
    await harness.close();
  }
});

// The setting is the whole gate: emptied, the window fetches nothing at all rather than falling
// back to a URL of the extension's own.
test('a window with no manifest url configured checks nothing', async () => {
  const harness = await startHarness({
    installedVersion: '0.0.7',
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
  });
  try {
    await waitFor(
      () => harness.controller.requests.some((entry) => entry.url === '/environments'),
      'the window to seed its fleet'
    );
    await settle();

    assert.deepStrictEqual(
      harness.controller.requests.filter((entry) => (entry.url || '').startsWith('/desktop')),
      []
    );
  } finally {
    await harness.close();
  }
});

// --- the timers view (R7) -----------------------------------------------------------------------

// Two timers as the timer channel carries them. The next runs sit in a year of their own, so a
// description reads the same whenever the suite runs: dated, and with the year.
const NIGHTLY: Timer = {
  timerId: 't-a',
  repo: 'KubeCoderApp/KubeCoder',
  title: 'Nightly triage',
  prompt: 'Triage the inbox.',
  cron: '0 3 * * *',
  timezone: 'Europe/Amsterdam',
  createdAt: '2026-09-18T08:00:00Z',
  lastForcedStop: null,
  failedRuns: null,
  retryAt: null,
  inError: false,
  nextRunAt: '2030-01-05T02:00:00Z',
};

const WEEKLY: Timer = {
  timerId: 't-b',
  repo: 'pvginkel/HelmCharts',
  title: 'Weekly digest',
  prompt: 'Summarise the week.',
  cron: '0 9 * * 1',
  timezone: 'Europe/Amsterdam',
  createdAt: '2026-09-18T08:00:00Z',
  lastForcedStop: null,
  failedRuns: null,
  retryAt: null,
  inError: false,
  nextRunAt: '2030-01-07T08:00:00Z',
};

const TIMER_RUN_PATH = 'POST /timers/t-a/run';
const TIMER_DELETE_PATH = 'DELETE /timers/t-a';

function timersView(harness: Harness): RecordedTreeView {
  return viewOf(harness, TIMERS_VIEW_ID);
}

function timersProvider(harness: Harness): vscode.TreeDataProvider<unknown> {
  return timersView(harness).options.treeDataProvider;
}

// The timer rows the view is holding. `getChildren` answers off the store, so this can be polled.
function timerRows(harness: Harness): Timer[] {
  const children = timersProvider(harness).getChildren();
  return (Array.isArray(children) ? children : []) as Timer[];
}

async function timerItems(harness: Harness): Promise<FakeTreeItem[]> {
  const rendered = await Promise.all(
    timerRows(harness).map((row) => timersProvider(harness).getTreeItem(row))
  );
  return rendered as unknown as FakeTreeItem[];
}

function timersSettle(harness: Harness, count: number): Promise<void> {
  return waitFor(() => timerRows(harness).length === count, count + ' timer rows');
}

// How many times the timers view has been told to re-render since the call.
function countTimerRenders(harness: Harness): () => number {
  const changed = timersProvider(harness).onDidChangeTreeData;
  assert.ok(changed);
  let renders = 0;
  changed(() => {
    renders += 1;
  });
  return () => renders;
}

// The row the view is holding for one timer, re-read rather than remembered: every frame replaces
// the element the host would hand a command.
function timerRow(harness: Harness, timerId: string): Timer {
  const found = timerRows(harness).find((row) => row.timerId === timerId);
  assert.ok(found !== undefined, timerId + ' is not a row');
  return found;
}

// The calls the timer verbs made, in order. The seed and the stream dial are neither.
function timerCalls(harness: Harness): Array<{ method?: string; url?: string; body?: string }> {
  return harness.controller.requests
    .filter((seen) => seen.url !== '/stream' && seen.url !== '/environments')
    .map((seen) => ({ method: seen.method, url: seen.url, body: seen.body }));
}

// A window holding the fleet and the timers the controller's connect seed carries. `seed` is the
// harness's own array, so a test that edits it changes what the next connection is seeded with.
async function timersHarness(
  seed: Array<{ event: string; data: unknown }>,
  options: HarnessOptions = {}
): Promise<Harness> {
  const harness = await startHarness({
    secrets: { [CREDENTIAL_SECRET_KEY]: CREDENTIAL },
    controller: { status: 202, body: NIGHTLY },
    ...options,
    routes: { '/environments': { status: 200, body: FLEET }, ...(options.routes || {}) },
    streamSeed: seed,
  });
  await rowsSettle(harness, FLEET.items.length);
  await timersSettle(harness, seed.filter((frame) => frame.event === 'timer').length);
  return harness;
}

function timerSeed(...timers: Timer[]): Array<{ event: string; data: unknown }> {
  return timers.map((timer) => ({ event: 'timer', data: timer }));
}

// R7/R8, off the connect seed: one row per timer of every project, in title order, each reading
// its title, then its project and next run in the timer's own zone with no zone named. Nothing
// fetches a timer list — the stream is the whole source.
test('the connect seed fills the timers view', async () => {
  const harness = await timersHarness(timerSeed(WEEKLY, NIGHTLY));
  try {
    const rendered = await timerItems(harness);
    assert.deepStrictEqual(
      rendered.map((item) => [item.label, item.id, item.description]),
      [
        ['Nightly triage', 't-a', 'KubeCoderApp/KubeCoder · 5 Jan 2030 03:00'],
        ['Weekly digest', 't-b', 'pvginkel/HelmCharts · 7 Jan 2030 09:00'],
      ]
    );
    const [nightly] = rendered;
    assert.strictEqual(nightly.iconPath && nightly.iconPath.id, 'clock');
    assert.strictEqual(nightly.contextValue, TIMER_ROW_CONTEXT + ' run delete');
    assert.strictEqual(nightly.collapsibleState, undefined);
    const hover = markdownTooltip(nightly);
    assert.ok(hover !== undefined);
    assert.notStrictEqual(hover.supportThemeIcons, true);
    assert.match(hover.value, /Schedule: cron `0 3 \* \* \*`/);
    assert.match(hover.value, /Last success: never/);

    assert.deepStrictEqual(
      harness.controller.requests.map((seen) => seen.url),
      ['/stream', '/environments']
    );
  } finally {
    await harness.close();
  }
});

// A `timer` frame replaces its row in place — the id is the timer's, so the host keeps the row it
// was showing — and a `timer-gone` removes it.
test('a timer frame replaces its row in place and a timer-gone removes it', async () => {
  const harness = await timersHarness(timerSeed(NIGHTLY, WEEKLY));
  try {
    harness.controller.stream.push('timer', {
      ...NIGHTLY,
      running: {
        scheduledFor: '2026-09-19T01:00:00Z',
        startedAt: '2026-09-19T01:00:05Z',
        envId: 'env-a',
        startedEnvironment: false,
      },
    });
    await waitFor(() => timerRow(harness, 't-a').running !== undefined, 'the run to land');
    const [running] = await timerItems(harness);
    assert.strictEqual(running.id, 't-a');
    assert.strictEqual(running.iconPath && running.iconPath.id, 'sync~spin');
    assert.strictEqual(running.contextValue, TIMER_ROW_CONTEXT + ' delete');

    harness.controller.stream.push('timer-gone', { timerId: 't-a' });
    await timersSettle(harness, 1);
    assert.strictEqual(timerRows(harness)[0].timerId, 't-b');

    harness.controller.stream.push('timer-gone', { timerId: 't-b' });
    await timersSettle(harness, 0);
  } finally {
    await harness.close();
  }
});

// Slice 255 (V09): a one-off's retry cycle as the timer channel carries it — the failure a retry
// follows, then the fourth failure and the error state. The row shows each as its frame lands,
// Run Now and Delete stay on it, and nothing is announced (D231).
test('a one-off row follows its retries into the error state and announces nothing', async () => {
  const digest: Timer = {
    ...NIGHTLY,
    cron: null,
    at: '2030-01-05T02:00:00Z',
    nextRunAt: '2030-01-05T02:00:00Z',
  };
  const skipped = {
    scheduledFor: '2030-01-05T02:00:00Z',
    startedAt: '2030-01-05T02:00:00Z',
    endedAt: '2030-01-05T02:00:01Z',
    outcome: 'skipped',
    reason: 'in-use',
  };
  const harness = await timersHarness(timerSeed(digest));
  try {
    harness.controller.stream.push('timer', {
      ...digest,
      failedRuns: 1,
      retryAt: '2030-01-05T03:00:01Z',
      nextRunAt: '2030-01-05T03:00:01Z',
      lastFailure: skipped,
    });
    await waitFor(() => timerRow(harness, 't-a').failedRuns === 1, 'the first failure');
    const [retrying] = await timerItems(harness);
    assert.strictEqual(retrying.description, 'KubeCoderApp/KubeCoder · retry 1 at 5 Jan 2030 04:00');
    assert.strictEqual(retrying.iconPath && retrying.iconPath.id, 'warning');
    assert.strictEqual(retrying.contextValue, TIMER_ROW_CONTEXT + ' run delete');
    assert.match(markdownTooltip(retrying)?.value || '', /Next run: retry 1 at 5 Jan 2030 04:00/);

    harness.controller.stream.push('timer', {
      ...digest,
      failedRuns: 4,
      retryAt: null,
      inError: true,
      nextRunAt: null,
      lastFailure: { ...skipped, startedAt: '2030-01-05T05:00:03Z', endedAt: '2030-01-05T05:00:04Z' },
    });
    await waitFor(() => timerRow(harness, 't-a').inError, 'the error state');
    const [inError] = await timerItems(harness);
    assert.strictEqual(inError.description, 'KubeCoderApp/KubeCoder · in error');
    assert.strictEqual(inError.iconPath && inError.iconPath.id, 'circle-slash');
    assert.strictEqual(inError.contextValue, TIMER_ROW_CONTEXT + ' run delete');
    const hover = markdownTooltip(inError);
    assert.ok(hover !== undefined);
    assert.notStrictEqual(hover.supportThemeIcons, true);
    assert.match(hover.value, /In error\. Its retries are used up: it runs again only on Run Now\./);

    assert.deepStrictEqual(harness.host.messages, []);
  } finally {
    await harness.close();
  }
});

// The views move with their own readings: a timer moves no environment row, and a session set no
// timer row — while an environment's state does re-render the timers, whose hovers name it.
test('a timer frame re-renders the timers view alone', async () => {
  const harness = await timersHarness(timerSeed(NIGHTLY));
  try {
    let environmentRenders = 0;
    let timerRenders = 0;
    const environmentChanged = provider(harness).onDidChangeTreeData;
    const timersChanged = timersProvider(harness).onDidChangeTreeData;
    assert.ok(environmentChanged && timersChanged);
    environmentChanged(() => {
      environmentRenders += 1;
    });
    timersChanged(() => {
      timerRenders += 1;
    });

    harness.controller.stream.push('timer', { ...NIGHTLY, title: 'Nightly sweep' });
    await waitFor(() => timerRow(harness, 't-a').title === 'Nightly sweep', 'the timer frame');
    assert.strictEqual(environmentRenders, 0);
    assert.strictEqual(timerRenders, 1);

    await pushSessions(harness, 'env-a', TWO_SESSIONS.sessions);
    assert.strictEqual(timerRenders, 1);

    harness.controller.stream.push('state', snapshot('env-a', { name: 'renamed' }));
    await labelsSettle(harness, ['bravo', 'renamed']);
    assert.strictEqual(timerRenders, 2);
  } finally {
    await harness.close();
  }
});

// NIGHTLY having run at 03:00 in Amsterdam on 19 September 2026 and next running at 03:00 on the
// 20th: a row that reads both off one day.
const RAN_TODAY: Timer = {
  ...NIGHTLY,
  nextRunAt: '2026-09-20T01:00:00Z',
  lastSuccess: {
    scheduledFor: '2026-09-19T01:00:00Z',
    startedAt: '2026-09-19T01:00:00Z',
    endedAt: '2026-09-19T01:04:00Z',
    envId: 'env-a',
    sessionName: 'claude-3',
    result: 'Triaged four cards.',
  },
};

const MINUTE_MS = 60 * 1000;

// "Today" is decided at render, so the day changing is a re-render with nothing on the stream to
// announce it — the one the view makes itself, at midnight in the timer's zone: 22:00 UTC, when
// the UTC day has two hours left to run.
test('the timers view re-renders when the day changes in the timer zone', async () => {
  const harness = await timersHarness(timerSeed(RAN_TODAY), {
    clockAt: Date.parse('2026-09-19T21:50:00Z'),
  });
  try {
    const renders = countTimerRenders(harness);
    const [before] = await timerItems(harness);
    assert.strictEqual(before.description, 'KubeCoderApp/KubeCoder · 20 Sep 03:00');
    assert.match(markdownTooltip(before)?.value || '', /Last success: 03:00 in /);
    const requests = harness.controller.requests.length;

    await harness.clock.advance(10 * MINUTE_MS - 1);
    assert.strictEqual(renders(), 0);
    await harness.clock.advance(1);
    assert.strictEqual(renders(), 1);

    const [after] = await timerItems(harness);
    assert.strictEqual(after.description, 'KubeCoderApp/KubeCoder · 03:00');
    assert.match(markdownTooltip(after)?.value || '', /Last success: 19 Sep 03:00 in /);

    // The re-render arms the next day's: the fleet stays quiet and the view keeps up.
    await harness.clock.advance(24 * 60 * MINUTE_MS - 1);
    assert.strictEqual(renders(), 1);
    await harness.clock.advance(1);
    assert.strictEqual(renders(), 2);
    const [nextDay] = await timerItems(harness);
    assert.strictEqual(nextDay.description, 'KubeCoderApp/KubeCoder · 20 Sep 03:00');
    assert.strictEqual(harness.controller.requests.length, requests);
  } finally {
    await harness.close();
  }
});

// The clock the day watch's timers run on can stand still while the machine sleeps; the wall clock
// does not. A machine asleep from 14:00 to 02:00 re-renders within a minute of waking rather than
// at the ten hours to midnight it had left when it went to sleep.
test('a machine that slept through the day change re-renders the timers on waking', async () => {
  const harness = await timersHarness(timerSeed(RAN_TODAY), {
    clockAt: Date.parse('2026-09-19T12:00:00Z'),
  });
  try {
    const renders = countTimerRenders(harness);
    harness.clock.sleep(12 * 60 * MINUTE_MS);
    assert.strictEqual(renders(), 0);

    await harness.clock.advance(TIMERS_DAY_CHECK_MS);
    assert.strictEqual(renders(), 1);
    const [after] = await timerItems(harness);
    assert.match(markdownTooltip(after)?.value || '', /Last success: 19 Sep 03:00 in /);
  } finally {
    await harness.close();
  }
});

// The watch is held while there are timers to show and not a moment past them: the last timer
// going drops it, and so does the window unloading.
test('the day watch goes with the timers and with the window', async () => {
  const harness = await timersHarness(timerSeed(RAN_TODAY));
  try {
    assert.strictEqual(harness.clock.pending(), 1);
    harness.controller.stream.push('timer-gone', { timerId: RAN_TODAY.timerId });
    await timersSettle(harness, 0);
    assert.strictEqual(harness.clock.pending(), 0);
  } finally {
    await harness.close();
  }

  const unloaded = await timersHarness(timerSeed(RAN_TODAY));
  assert.strictEqual(unloaded.clock.pending(), 1);
  await unloaded.close();
  assert.strictEqual(unloaded.clock.pending(), 0);
});

// A reconnect is a fresh seed: the fetch drops every timer and the new connection's seed refills
// them, so a timer deleted while the window was not listening is gone.
test('a reconnect replaces the timers with the new seed', async () => {
  const seed = timerSeed(NIGHTLY, WEEKLY);
  const harness = await timersHarness(seed);
  try {
    seed.splice(0, 1);
    harness.controller.stream.drop();

    await waitFor(() => harness.controller.stream.connections === 2, 'the stream to be reopened');
    await timersSettle(harness, 1);
    assert.strictEqual(timerRows(harness)[0].timerId, 't-b');
  } finally {
    await harness.close();
  }
});

// The seed alone must move the view: when every held timer was deleted while the window was not
// listening, no `timer` frame follows it to re-render the rows.
test('a reconnect whose seed carries no held timer re-renders the view', async () => {
  const seed = timerSeed(NIGHTLY);
  const harness = await timersHarness(seed);
  try {
    const renders = countTimerRenders(harness);
    seed.splice(0);
    harness.controller.stream.drop();

    await waitFor(() => harness.controller.stream.connections === 2, 'the stream to be reopened');
    await timersSettle(harness, 0);
    assert.ok(renders() > 0, 'the seed re-rendered no timer row');
  } finally {
    await harness.close();
  }
});

// The timers go with the credential, as the environment rows do.
test('clearing the credential empties the timers view', async () => {
  const harness = await timersHarness(timerSeed(NIGHTLY));
  try {
    const renders = countTimerRenders(harness);
    await harness.invoke(CLEAR_CREDENTIAL_COMMAND_ID);

    assert.deepStrictEqual(timerRows(harness), []);
    assert.strictEqual(renders(), 1);
  } finally {
    await harness.close();
  }
});

// The hover names an environment by the label the environment view draws, and one this window does
// not hold by its env-id.
test('the timer hover names environments by the fleet label', async () => {
  const harness = await timersHarness(
    timerSeed({
      ...NIGHTLY,
      lastFailure: {
        scheduledFor: '2026-09-18T01:00:00Z',
        startedAt: '2026-09-18T01:00:05Z',
        endedAt: '2026-09-18T01:00:06Z',
        outcome: 'skipped',
        reason: 'in-use',
        judged: [
          { envId: 'env-a', detail: 'session claude-2 is working' },
          { envId: 'env-z', detail: 'not running (stopped)' },
        ],
      },
    })
  );
  try {
    const [row] = await timerItems(harness);
    assert.strictEqual(row.iconPath && row.iconPath.id, 'warning');
    const hover = markdownTooltip(row);
    assert.ok(hover !== undefined);
    assert.match(hover.value, /skipped: every environment was in use:/);
    assert.match(hover.value, /• alpha: session claude\\-2 is working/);
    assert.match(hover.value, /• env\\-z: not running \\\(stopped\\\)/);
  } finally {
    await harness.close();
  }
});

// Run now: a POST on the timer's run route, bearing the credential, with no confirmation. The row
// moves when the timer's own frame lands, not here.
test('run now posts the timer run route with no confirmation', async () => {
  const harness = await timersHarness(timerSeed(NIGHTLY));
  try {
    await harness.invoke(RUN_TIMER_COMMAND_ID, timerRow(harness, 't-a'));

    assert.deepStrictEqual(timerCalls(harness), [
      { method: 'POST', url: '/timers/t-a/run', body: undefined },
    ]);
    assert.deepStrictEqual(harness.host.warnings, []);
    assert.deepStrictEqual(harness.host.errors, []);
    for (const seen of harness.controller.requests) {
      assert.strictEqual(seen.authorization, 'Bearer ' + CREDENTIAL);
    }
  } finally {
    await harness.close();
  }
});

// A press's failure reaches the operator who pressed it, in the controller's own words.
test('a refused run now is reported with the controller own words', async () => {
  const harness = await timersHarness(timerSeed(NIGHTLY), {
    routes: {
      [TIMER_RUN_PATH]: {
        status: 409,
        body: { type: 'conflict', title: 'The timer store is unreadable', status: 409 },
      },
    },
  });
  try {
    await harness.invoke(RUN_TIMER_COMMAND_ID, timerRow(harness, 't-a'));

    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: could not run timer Nightly triage — The timer store is unreadable',
    ]);
  } finally {
    await harness.close();
  }
});

// The row as it was RENDERED can predate the run: the press is checked against the timer the store
// holds now, and a run in flight is said so rather than sent for the controller's `409`.
test('run now on a timer whose run began after the render calls nothing', async () => {
  const harness = await timersHarness(timerSeed(NIGHTLY));
  try {
    const rendered = timerRow(harness, 't-a');
    harness.controller.stream.push('timer', {
      ...NIGHTLY,
      running: {
        scheduledFor: '2026-09-19T01:00:00Z',
        startedAt: '2026-09-19T01:00:05Z',
        startedEnvironment: false,
      },
    });
    await waitFor(() => timerRow(harness, 't-a').running !== undefined, 'the run to land');

    await harness.invoke(RUN_TIMER_COMMAND_ID, rendered);

    assert.deepStrictEqual(timerCalls(harness), []);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: timer Nightly triage is already running.',
    ]);
  } finally {
    await harness.close();
  }
});

// Delete: a modal naming the timer and its project, then the DELETE.
test('delete confirms in a modal and then deletes the timer', async () => {
  const harness = await timersHarness(timerSeed(NIGHTLY), {
    warningAnswers: ['Delete'],
    routes: { [TIMER_DELETE_PATH]: { status: 204, body: '' } },
  });
  try {
    await harness.invoke(DELETE_TIMER_COMMAND_ID, timerRow(harness, 't-a'));

    assert.deepStrictEqual(harness.host.warnings, [
      {
        message: 'Delete timer Nightly triage · KubeCoderApp/KubeCoder?',
        modal: true,
        detail: "It runs no more, and it can't be restored.",
        items: ['Delete'],
      },
    ]);
    assert.deepStrictEqual(timerCalls(harness), [
      { method: 'DELETE', url: '/timers/t-a', body: undefined },
    ]);
    assert.deepStrictEqual(harness.host.errors, []);
    // The row leaves on the timer's own `timer-gone`, not on the answer.
    assert.strictEqual(timerRows(harness).length, 1);
  } finally {
    await harness.close();
  }
});

test('a dismissed delete deletes nothing', async () => {
  const harness = await timersHarness(timerSeed(NIGHTLY), { warningAnswers: [undefined] });
  try {
    await harness.invoke(DELETE_TIMER_COMMAND_ID, timerRow(harness, 't-a'));

    assert.strictEqual(harness.host.warnings.length, 1);
    assert.deepStrictEqual(timerCalls(harness), []);
  } finally {
    await harness.close();
  }
});

// A delete answered `not-found` did what was asked — the timer was already gone — and any other
// refusal is reported.
test('a delete of a timer already gone reports nothing, and another refusal is reported', async () => {
  const gone = await timersHarness(timerSeed(NIGHTLY), {
    warningAnswers: ['Delete'],
    routes: {
      [TIMER_DELETE_PATH]: {
        status: 404,
        body: { type: 'not-found', title: 'Timer not found', status: 404 },
      },
    },
  });
  try {
    await gone.invoke(DELETE_TIMER_COMMAND_ID, timerRow(gone, 't-a'));

    assert.strictEqual(timerCalls(gone).length, 1);
    assert.deepStrictEqual(gone.host.errors, []);
  } finally {
    await gone.close();
  }

  const refused = await timersHarness(timerSeed(NIGHTLY), {
    warningAnswers: ['Delete'],
    routes: {
      [TIMER_DELETE_PATH]: {
        status: 409,
        body: { type: 'conflict', title: 'The timer store is unreadable', status: 409 },
      },
    },
  });
  try {
    await refused.invoke(DELETE_TIMER_COMMAND_ID, timerRow(refused, 't-a'));

    assert.deepStrictEqual(refused.host.errors, [
      'KubeCoder: could not delete timer Nightly triage — The timer store is unreadable',
    ]);
  } finally {
    await refused.close();
  }
});

// A row whose timer has left the store is an answer, not a silence — and neither verb calls.
test('a press on a timer the window no longer holds is reported', async () => {
  const harness = await timersHarness(timerSeed(NIGHTLY), { warningAnswers: ['Delete'] });
  try {
    const rendered = timerRow(harness, 't-a');
    harness.controller.stream.push('timer-gone', { timerId: 't-a' });
    await timersSettle(harness, 0);

    await harness.invoke(RUN_TIMER_COMMAND_ID, rendered);
    await harness.invoke(DELETE_TIMER_COMMAND_ID, rendered);

    assert.deepStrictEqual(timerCalls(harness), []);
    assert.deepStrictEqual(harness.host.warnings, []);
    assert.deepStrictEqual(harness.host.errors, [
      'KubeCoder: timer Nightly triage no longer exists.',
      'KubeCoder: timer Nightly triage no longer exists.',
    ]);
  } finally {
    await harness.close();
  }
});

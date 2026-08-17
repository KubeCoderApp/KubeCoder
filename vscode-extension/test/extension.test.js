'use strict';

// Wiring coverage over extension.js (slice 131, R4). The real activate() runs against
// the fake VS Code host and real localhost servers (test/support/harness.js), so what
// is asserted here is what the extension WIRED — what it registered, what it asked the
// host for, what it disposed, and which branch each failure took.
//
// It is not host coverage and must never be read as any: whether a real terminal
// exposes its injected env back, whether a tab closes when its process exits, whether
// a task panel outlives its command — all of that stays in docs/live-verification.md
// and none of it is reachable from here.

const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { withHarness, environmentBody, waitFor, sleep, TOKEN } = require('./support/harness');
const { TaskScope, TaskPanelKind, TaskRevealKind } = require('./support/fake-vscode');
const manifest = require('../package.json');

const WARNINGS_COMMAND = 'kubecoder.environmentWarnings';
const STOP_COMMAND = 'kubecoder.stopEnvironment';
const SPINNER_TEXT = '$(sync~spin) KubeCoder: restarting';

// One warning, so the item's warning presentation is a single stable string.
const ISSUES = [
  { severity: 'warning', title: 'catalog service "postgres" is not in the catalog' },
];
const WARNING_TEXT = '$(warning) KubeCoder: 1 warning';

// The list a restart resolves back DOWN to ISSUES. A post-restart re-read returning a
// different, non-empty list is the only shape under which the item's rebuild is
// observable at all: an unchanged list rewrites the text that is already standing,
// and an empty one retires the item without rebuilding anything.
const MORE_ISSUES = [
  { severity: 'error', title: 'secret "openbao/app/api-key" is not resolvable' },
  ...ISSUES,
];
const MORE_TEXT = '$(error) KubeCoder: 1 error and 1 warning';

function withIssues() {
  return [{ status: 200, body: environmentBody(ISSUES) }];
}

function runningSession(name, cwd) {
  return { name, cwd, state: 'running', mode: 'interactive' };
}

// ---------------------------------------------------------------------------
// Activation never throws (EX-08)
// ---------------------------------------------------------------------------

test('activation resolves with every wired-up read failing', async () => {
  await withHarness(
    {
      sessions: { status: 500, body: { error: 'worker is unwell' } },
      environmentResponses: [
        { status: 503, body: { type: 'service-unavailable', title: 'Unavailable' } },
      ],
    },
    async (harness) => {
      await harness.activate();
      await harness.settle();

      assert.deepStrictEqual(harness.host.liveTerminals, []);
      assert.strictEqual(harness.host.item, null);
      assert.strictEqual(harness.host.notifications.length, 0);
      assert.strictEqual(harness.host.outputChannels.length, 1);
      assert.strictEqual(
        harness.host.logMatching('warning surface not built, issues read failed:').length,
        1
      );
      // The failure is named, and the credential that was sent is not in the naming.
      for (const line of harness.host.logLines) {
        assert.ok(!line.includes(TOKEN), line);
      }
    }
  );
});

test('activation resolves and reads nothing when the controller is unconfigured', async () => {
  await withHarness({ env: { KUBECODER_ENV_TOKEN: undefined } }, async (harness) => {
    await harness.activate();
    await harness.settle();

    assert.strictEqual(harness.controller.environmentReads, 0);
    assert.strictEqual(harness.host.item, null);
    assert.strictEqual(
      harness.host.logMatching(
        'warning surface not built: the controller is not configured for this pod: KUBECODER_ENV_TOKEN unset'
      ).length,
      1
    );
  });
});

test('a failed window-id injection leaves activation intact and this window fail-open', async () => {
  await withHarness({ injectionError: new Error('collection unavailable') }, async (harness) => {
    await harness.activate();
    await harness.settle();

    assert.strictEqual(harness.windowId, '');
    assert.strictEqual(harness.host.logMatching('window id mint/injection failed').length, 1);

    // A window with no id declares nothing — the base path, byte-identical to the
    // pre-routing request — and opens every signal, whoever it is addressed to.
    await waitFor(() => harness.worker.eventRequests.length >= 1);
    assert.strictEqual(harness.worker.eventRequests[0], '/local/sessions/events');

    harness.pushSignal({ name: 'elsewhere', cwd: '/work/repo', windowId: 'WIN-OTHER' });
    await waitFor(() => harness.host.liveTerminals.length === 1);
  });
});

test('activation resolves when the startup notification thenable rejects', async () => {
  await withHarness({ environmentResponses: withIssues() }, async (harness) => {
    harness.host.notificationResponses = [{ reject: new Error('host went away') }];

    await harness.activate();
    await waitFor(() => harness.host.logMatching('warning notification failed:').length === 1);

    // The rejection was owned in lib/, so the surface it was reporting still stands.
    assert.ok(harness.host.item);
    assert.strictEqual(harness.host.item.disposed, false);
  });
});

test('the title-variable registration is the one failure that fails activation', async () => {
  await withHarness({}, async (harness) => {
    harness.host.executeCommandErrors.set(
      'registerWindowTitleVariable',
      new Error('command not found')
    );

    await assert.rejects(() => harness.activate(), /command not found/);
    await harness.settle();

    // Everything else was already wired by the time it could fail: it runs last.
    const registered = harness.host.commandRegistrations.map((entry) => entry.id);
    for (const contributed of manifest.contributes.commands) {
      assert.ok(registered.includes(contributed.command), contributed.command);
    }
    assert.strictEqual(harness.consumerOptions.length, 1);
    assert.strictEqual(harness.worker.sessionReads, 1);
  });
});

test('the title context key is set before the variable is registered', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();

    assert.deepStrictEqual(
      harness.host.executedCommands.map((entry) => entry.command),
      ['setContext', 'registerWindowTitleVariable']
    );
    assert.strictEqual(harness.host.executedCommands[0].args[0], 'kubecoder.rootName');
    assert.deepStrictEqual(harness.host.executedCommands[1].args, [
      'kubecoderRootName',
      'kubecoder.rootName',
    ]);
  });
});

// ---------------------------------------------------------------------------
// Registration and teardown
// ---------------------------------------------------------------------------

test('every contributed command is registered, and only the warning entry is not contributed', async () => {
  await withHarness({ environmentResponses: withIssues() }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);

    const registered = harness.host.commandRegistrations.map((entry) => entry.id);
    const contributed = new Set(manifest.contributes.commands.map((entry) => entry.command));
    for (const id of contributed) {
      assert.ok(registered.includes(id), id + ' is contributed but not registered');
    }
    // The warning surface's command is deliberately NOT in the manifest, so the
    // palette offers no manual entry point into the restart flow — Stop is the one
    // lifecycle verb that IS contributed.
    assert.deepStrictEqual(
      registered.filter((id) => !contributed.has(id)),
      [WARNINGS_COMMAND]
    );
  });
});

test('teardown disposes what activation created and stops the SSE consumer', async () => {
  await withHarness({ environmentResponses: withIssues() }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);
    await waitFor(() => harness.worker.eventRequests.length >= 1);

    // Drop the stream so the consumer is mid-reconnect-loop when it is disposed —
    // a stopped consumer that only looked stopped would dial again below.
    harness.endStreams();
    await waitFor(() => harness.worker.eventRequests.length >= 2);

    harness.disposeExtension();
    const dialsAtTeardown = harness.worker.eventRequests.length;
    await sleep(700);

    assert.strictEqual(harness.worker.eventRequests.length, dialsAtTeardown);
    assert.strictEqual(harness.host.outputChannels[0].disposed, true);
    assert.strictEqual(harness.host.item.disposed, true);
    assert.ok(harness.host.commandRegistrations.every((entry) => entry.disposed));
  });
});

// ---------------------------------------------------------------------------
// The restore loop and the SSE open path
// ---------------------------------------------------------------------------

test('the reads are wired to the worker localhost surface', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    // The harness redirects the port; these are the values extension.js passed, so
    // the production endpoint is pinned rather than bypassed.
    assert.deepStrictEqual(harness.sessionOptions[0], {
      host: '127.0.0.1',
      port: 44556,
      path: '/local/sessions',
      timeoutMs: 1500,
    });
    assert.strictEqual(harness.consumerOptions[0].host, '127.0.0.1');
    assert.strictEqual(harness.consumerOptions[0].port, 44556);

    await waitFor(() => harness.worker.eventRequests.length >= 1);
    assert.strictEqual(
      harness.worker.eventRequests[0],
      '/local/sessions/events?windowId=' + harness.windowId
    );
  });
});

test('the restore opens one panel per live session and a re-run opens no second', async () => {
  const sessions = {
    status: 200,
    body: {
      sessions: [
        runningSession('claude', '/work/repo'),
        runningSession('claude-2', '/work/repo'),
        { name: 'programmatic', cwd: '/work/repo', state: 'running', mode: 'headless' },
        { name: 'gone', cwd: '/work/repo', state: 'exited', mode: 'interactive' },
        runningSession('outside', '/work/elsewhere'),
      ],
    },
  };
  // The folder set crosses the seam as fsPath strings; a session outside every folder
  // is what fails if that projection is ever mis-wired.
  const workspaceFolders = [{ name: 'repo', uri: { fsPath: '/work/repo' } }];
  await withHarness({ sessions, workspaceFolders }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.liveTerminals.length === 2);

    const [first, second] = harness.host.liveTerminals;
    assert.strictEqual(first.creationOptions.env.KUBECODER_VSCODE_SESSION_NAME, 'claude');
    assert.strictEqual(first.creationOptions.shellPath, 'kc');
    assert.deepStrictEqual(first.creationOptions.shellArgs, ['session', 'attach', 'claude']);
    assert.strictEqual(first.creationOptions.isTransient, true);
    assert.strictEqual(first.creationOptions.iconPath.id, 'sparkle');
    // show(!takeFocus): the first panel takes focus, the rest do not.
    assert.deepStrictEqual(first.shown, [false]);
    assert.strictEqual(second.creationOptions.env.KUBECODER_VSCODE_SESSION_NAME, 'claude-2');
    assert.deepStrictEqual(second.shown, [true]);
    // Nothing is typed into a session panel — the attach is the panel's own process.
    assert.deepStrictEqual(first.sentText, []);

    // What decides the re-run is planRestore's dedup over the identities read back
    // off the live panels, driven here through the real command. openPanel's own
    // guard is a second line against an interleaving nothing in this file can
    // provoke, and is not what this pins.
    await harness.host.runCommand('kubecoder.restoreSessions');
    assert.strictEqual(harness.worker.sessionReads, 2);
    assert.strictEqual(harness.host.liveTerminals.length, 2);
  });
});

test('a manual restore during the activation restore joins it and reads once', async () => {
  const sessions = {
    status: 200,
    body: { sessions: [runningSession('claude', '/work/repo')] },
  };
  // Hold the session read open so the command lands while the activation restore is
  // still outstanding.
  await withHarness({ sessions, sessionDelayMs: 150 }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.worker.sessionReads === 1);

    // Two runs would take two window.terminals snapshots and each find the panel
    // absent, which is the double-open REQ-18 / EX-06 serializes against.
    await harness.host.runCommand('kubecoder.restoreSessions');

    assert.strictEqual(harness.worker.sessionReads, 1);
    assert.strictEqual(harness.host.liveTerminals.length, 1);
  });
});

test('an open-session signal opens here, is routed away, or dedupes', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.worker.eventRequests.length >= 1);

    harness.pushSignal({
      name: 'from-telegram',
      cwd: '/work/repo',
      windowId: harness.windowId,
    });
    await waitFor(() => harness.host.liveTerminals.length === 1);
    // Never index 0's focus rule on this path: an async open reveals without stealing.
    assert.deepStrictEqual(harness.host.liveTerminals[0].shown, [true]);

    harness.pushSignal({ name: 'elsewhere', cwd: '/work/repo', windowId: 'WIN-OTHER' });
    await waitFor(
      () => harness.host.logMatching('signal is routed to window WIN-OTHER').length === 1
    );
    assert.strictEqual(harness.host.liveTerminals.length, 1);

    // A repeat of an open session is dropped. Frames on one stream are ordered, so a
    // following distinct signal opening second is what proves the repeat opened
    // nothing rather than merely not having arrived yet.
    harness.pushSignal({
      name: 'from-telegram',
      cwd: '/work/repo',
      windowId: harness.windowId,
    });
    harness.pushSignal({ name: 'second', cwd: '/work/repo', windowId: harness.windowId });
    await waitFor(() => harness.host.liveTerminals.length === 2);
    assert.deepStrictEqual(
      harness.host.liveTerminals.map(
        (terminal) => terminal.creationOptions.env.KUBECODER_VSCODE_SESSION_NAME
      ),
      ['from-telegram', 'second']
    );
  });
});

// ---------------------------------------------------------------------------
// The warning surface
// ---------------------------------------------------------------------------

test('an environment with no issues builds no surface at all', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.controller.environmentReads === 1);
    await sleep(25);

    assert.strictEqual(harness.host.item, null);
    assert.strictEqual(harness.host.notifications.length, 0);
    assert.strictEqual(
      harness.host.commandRegistrations.some((entry) => entry.id === WARNINGS_COMMAND),
      false
    );
  });
});

test('issues stand the item up and fire the startup notification once', async () => {
  await withHarness({ environmentResponses: withIssues() }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);

    const item = harness.host.item;
    assert.strictEqual(item.text, WARNING_TEXT);
    assert.strictEqual(item.command, WARNINGS_COMMAND);
    assert.strictEqual(item.name, 'KubeCoder Environment Warnings');
    assert.strictEqual(item.backgroundColor.id, 'statusBarItem.warningBackground');
    assert.strictEqual(item.shown, 1);
    assert.strictEqual(harness.host.notifications.length, 1);
    assert.deepStrictEqual(harness.host.notifications[0].buttons, ['Restart']);
    assert.strictEqual(harness.controller.authorizations[0], 'Bearer ' + TOKEN);
  });
});

test("the notification's Restart button reaches the restart flow", async () => {
  await withHarness({ environmentResponses: withIssues() }, async (harness) => {
    harness.host.notificationResponses = ['Restart'];
    harness.host.modalResponses = [undefined];

    await harness.activate();
    await waitFor(() => harness.host.modals.length === 1);

    // Dismissed at the dialog: the press reached the flow and issued nothing.
    assert.strictEqual(harness.controller.restartRequests.length, 0);
  });
});

// Every terminating branch of the restart flow leaves the item on a warning
// presentation or retires it — the spinner is never what the operator is left looking
// at. The sequence of assigned texts is what carries that: a final read alone cannot
// express "it spun exactly once and stopped".
//
// The refusal branches are one per class the restart route answers with, and each one
// asserts the pod survived it the only way this layer can see: the surface still
// standing on the issues the activation read returned, and no second read.
const ACCEPTED = { status: 202, body: environmentBody(ISSUES) };

const RESTART_FLOW_BRANCHES = [
  {
    label: 'a dismissed dialog issues nothing',
    modalResponses: [undefined],
    restarts: 0,
    reads: 1,
    retired: false,
    errors: 0,
  },
  {
    label: 'an accepted restart re-reads and keeps the item standing',
    modalResponses: ['Restart'],
    restartResponses: [ACCEPTED],
    restarts: 1,
    reads: 2,
    retired: false,
    errors: 0,
  },
  {
    label: 'a re-read that returns no issues retires the item',
    environmentResponses: [
      { status: 200, body: environmentBody(ISSUES) },
      { status: 200, body: environmentBody([]) },
    ],
    modalResponses: ['Restart'],
    restartResponses: [ACCEPTED],
    restarts: 1,
    reads: 2,
    retired: true,
    errors: 0,
  },
  {
    label: 'a re-read that fails is silent and keeps the standing presentation',
    environmentResponses: [
      { status: 200, body: environmentBody(ISSUES) },
      { status: 503, body: { type: 'service-unavailable', title: 'Unavailable' } },
    ],
    modalResponses: ['Restart'],
    restartResponses: [ACCEPTED],
    restarts: 1,
    reads: 2,
    retired: false,
    errors: 0,
    log: 'post-restart re-read failed:',
  },
  {
    label: 'a 422 refusal is reported with its composition error and ends the flow',
    modalResponses: ['Restart'],
    restartResponses: [
      {
        status: 422,
        body: {
          type: 'validation-error',
          title: '.kubecoder/config.yaml is invalid',
          detail: "manifest failed validation: tools.0.name: 'dev' is reserved",
        },
      },
    ],
    restarts: 1,
    reads: 1,
    retired: false,
    errors: 1,
    error:
      "KubeCoder restart failed: .kubecoder/config.yaml is invalid — manifest failed " +
      "validation: tools.0.name: 'dev' is reserved",
  },
  {
    label: 'an admission-blocked 409 is reported and ends the flow',
    modalResponses: ['Restart'],
    restartResponses: [
      {
        status: 409,
        body: {
          type: 'admission-blocked',
          title: 'No node can admit the environment',
          detail: 'the node has no room for this environment',
        },
      },
    ],
    restarts: 1,
    reads: 1,
    retired: false,
    errors: 1,
    error:
      'KubeCoder restart failed: No node can admit the environment — the node has no room ' +
      'for this environment',
  },
  {
    label: 'an unreadable catalog 503 is reported and ends the flow',
    modalResponses: ['Restart'],
    restartResponses: [
      {
        status: 503,
        body: { type: 'secret-catalog-unavailable', title: 'Secret catalog unavailable' },
      },
    ],
    restarts: 1,
    reads: 1,
    retired: false,
    errors: 1,
    error: 'KubeCoder restart failed: Secret catalog unavailable',
  },
];

for (const branch of RESTART_FLOW_BRANCHES) {
  test('the spinner never stands: ' + branch.label, async () => {
    await withHarness(
      {
        environmentResponses: branch.environmentResponses || withIssues(),
        restartResponses: branch.restartResponses || [],
      },
      async (harness) => {
        harness.host.notificationResponses = [undefined];
        harness.host.modalResponses = branch.modalResponses.slice();

        await harness.activate();
        await waitFor(() => harness.host.item !== null);
        const item = harness.host.item;

        await harness.host.runCommand(WARNINGS_COMMAND);

        assert.strictEqual(harness.controller.restartRequests.length, branch.restarts);
        assert.strictEqual(harness.controller.environmentReads, branch.reads);
        assert.strictEqual(item.disposed, branch.retired);
        assert.strictEqual(harness.host.errorMessages.length, branch.errors);
        if (branch.error) {
          assert.strictEqual(harness.host.errorMessages[0].message, branch.error);
        }
        if (branch.log) {
          assert.strictEqual(harness.host.logMatching(branch.log).length, 1);
        }
        // One dialog, whatever the answer: no branch opens a second.
        assert.strictEqual(harness.host.modals.length, 1);

        // The spinner showed once per restart issued, and never last.
        assert.strictEqual(
          item.textHistory.filter((text) => text === SPINNER_TEXT).length,
          branch.restarts
        );
        assert.strictEqual(item.textHistory[item.textHistory.length - 1], WARNING_TEXT);

        // The one-shot notification fired at activation and nowhere in the flow.
        assert.strictEqual(harness.host.notifications.length, 1);
      }
    );
  });
}

// The route and the request the flow issues, pinned once: this env's own restart route,
// with no body — the mode parameter that used to ride here has no successor.
test('the flow POSTs this environment\'s restart route, request-less', async () => {
  await withHarness(
    { environmentResponses: withIssues(), restartResponses: [ACCEPTED] },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      await harness.host.runCommand(WARNINGS_COMMAND);

      assert.deepStrictEqual(harness.controller.restartRequests, [
        { url: '/environments/kubecodertestrepo-a1b2c3/restart', body: '' },
      ]);
      assert.strictEqual(harness.controller.authorizations[1], 'Bearer ' + TOKEN);
    }
  );
});

test('the post-restart re-read is the second and last read the extension schedules', async () => {
  await withHarness(
    { environmentResponses: withIssues(), restartResponses: [ACCEPTED] },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      assert.strictEqual(harness.controller.environmentReads, 1);

      await harness.host.runCommand(WARNINGS_COMMAND);
      assert.strictEqual(harness.controller.environmentReads, 2);

      // Nothing re-reads on its own: no timer, no poll, no watcher.
      await sleep(300);
      assert.strictEqual(harness.controller.environmentReads, 2);
      assert.strictEqual(harness.host.notifications.length, 1);
    }
  );
});

test('the post-restart re-read rebuilds the standing item from the fresh issues', async () => {
  await withHarness(
    {
      environmentResponses: [
        { status: 200, body: environmentBody(MORE_ISSUES) },
        { status: 200, body: environmentBody(ISSUES) },
      ],
      restartResponses: [ACCEPTED],
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = harness.host.item;
      assert.strictEqual(item.text, MORE_TEXT);

      await harness.host.runCommand(WARNINGS_COMMAND);

      // The restart resolved one of the two. Every field the item presents carries the
      // fresh list — a surface still showing the activation read would be a stale
      // warning standing for the life of the window.
      assert.strictEqual(item.disposed, false);
      assert.strictEqual(item.text, WARNING_TEXT);
      assert.strictEqual(item.tooltip, 'Warning: ' + ISSUES[0].title);
      assert.strictEqual(item.backgroundColor.id, 'statusBarItem.warningBackground');
    }
  );
});

test('a Restart press during a running flow joins it and opens no second dialog', async () => {
  await withHarness(
    {
      environmentResponses: withIssues(),
      restartResponses: [ACCEPTED],
      // Hold the restart open so the second press lands inside the first flow.
      restartDelayMs: 150,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      // Two answers scripted: a second dialog would find one waiting for it.
      harness.host.modalResponses = ['Restart', 'Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);

      const first = harness.host.runCommand(WARNINGS_COMMAND);
      await waitFor(() => harness.controller.restartRequests.length === 1);
      const second = harness.host.runCommand(WARNINGS_COMMAND);

      // The "joins it" half, asserted on the SECOND press alone: its promise settles
      // only once the running flow has, which the post-restart re-read marks. A guard
      // handing back a fresh resolved promise instead of the in-flight one returns
      // here with the restart still open and that read not yet made.
      await second;
      assert.strictEqual(harness.controller.environmentReads, 2);
      await first;

      // The item can never show two overlapping states because there is only ever
      // one flow: the second entry point awaits the running one.
      assert.strictEqual(harness.host.modals.length, 1);
      assert.strictEqual(harness.controller.restartRequests.length, 1);
    }
  );
});

test('a retired item cannot be resurrected by a later Restart press', async () => {
  await withHarness(
    {
      environmentResponses: [
        { status: 200, body: environmentBody(ISSUES) },
        { status: 200, body: environmentBody([]) },
      ],
      restartResponses: [ACCEPTED],
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      await harness.host.runCommand(WARNINGS_COMMAND);
      assert.strictEqual(harness.host.item.disposed, true);

      // The startup notification may still be on screen; its button must find the
      // surface gone rather than rebuild it.
      await harness.host.runCommand(WARNINGS_COMMAND);
      assert.strictEqual(harness.host.modals.length, 1);
      assert.strictEqual(harness.controller.restartRequests.length, 1);
      assert.strictEqual(harness.controller.environmentReads, 2);
      assert.strictEqual(harness.host.statusBarItems.length, 1);
    }
  );
});

// ---------------------------------------------------------------------------
// Recovery mode, and the fix→restart loop against a floor pod (slice 151, R13)
// ---------------------------------------------------------------------------

// The controller's recovery entry: one error whose detail carries the refusal verbatim.
const REFUSAL = "manifest failed validation: tools.0.name: 'dev' is reserved";
const RECOVERY_ISSUES = [
  {
    severity: 'error',
    title: 'The environment is in recovery mode',
    detail:
      "KubeCoder refused this environment's configuration, so it is in recovery mode — a " +
      "minimal pod with the repository checkout, and none of the environment's own services, " +
      'ports or tools: ' +
      REFUSAL +
      '. Fix .kubecoder/config.yaml, then restart the environment (or stop and start it ' +
      'again) to return to normal mode.',
  },
];
const RECOVERY_TEXT = '$(error) KubeCoder: Recovery mode';

function recoveryRead() {
  return { status: 200, body: environmentBody(RECOVERY_ISSUES, 'recovery') };
}

test('a recovery env stands the surface up saying so, refusal and all', async () => {
  await withHarness({ environmentResponses: [recoveryRead()] }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);

    const item = harness.host.item;
    assert.strictEqual(item.text, RECOVERY_TEXT);
    assert.strictEqual(item.backgroundColor.id, 'statusBarItem.errorBackground');
    assert.ok(item.tooltip.includes(REFUSAL), item.tooltip);

    // The one-shot notification carries the controller's entry verbatim — the whole
    // refusal reaches the dev without them opening anything.
    assert.strictEqual(harness.host.notifications.length, 1);
    assert.strictEqual(
      harness.host.notifications[0].message,
      'Error: ' + RECOVERY_ISSUES[0].title + ' — ' + RECOVERY_ISSUES[0].detail
    );
  });
});

// THE JOURNEY THE SLICE PROMISES, from the IDE's side (R13): the dev fixes
// .kubecoder/config.yaml inside the floor pod and presses Restart. A recovery env is
// running, so the restart re-reads the fixed file, composes cleanly and recreates the
// pod in normal mode — and the post-restart re-read finds an env with nothing left to
// report. One dialog, one call, and nothing between the press and the recreate.
test('the dev fixes the file and restarts a recovery env back to normal from the IDE', async () => {
  await withHarness(
    {
      environmentResponses: [
        recoveryRead(),
        { status: 200, body: environmentBody([]) },
      ],
      restartResponses: [{ status: 202, body: environmentBody([]) }],
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = harness.host.item;

      await harness.host.runCommand(WARNINGS_COMMAND);

      // The dialog the dev acted on named the mode and quoted the refusal.
      assert.strictEqual(
        harness.host.modals[0].message,
        'Environment "Test Repo" is in recovery mode and reports 1 error.'
      );
      assert.ok(harness.host.modals[0].detail.includes(REFUSAL), harness.host.modals[0].detail);
      assert.deepStrictEqual(harness.host.modals[0].buttons, ['Restart']);
      assert.strictEqual(harness.host.modals.length, 1);

      assert.deepStrictEqual(harness.controller.restartRequests, [
        { url: '/environments/kubecodertestrepo-a1b2c3/restart', body: '' },
      ]);
      // Normal again with nothing to report: the surface is gone, and no failure was
      // ever put in front of the dev.
      assert.strictEqual(item.disposed, true);
      assert.strictEqual(harness.host.errorMessages.length, 0);
      assert.strictEqual(harness.controller.environmentReads, 2);
    }
  );
});

// The other side of the same journey: a second bad edit is refused before anything is
// torn down, so the dev keeps the floor pod they are working inside and reads the new
// refusal where they are — the surface still standing, not left spinning.
test('a re-refused fix leaves the recovery surface standing and names the refusal', async () => {
  await withHarness(
    {
      environmentResponses: [recoveryRead()],
      restartResponses: [
        {
          status: 422,
          body: {
            type: 'validation-error',
            title: '.kubecoder/config.yaml is invalid',
            detail: 'manifest failed validation: ports.0.port: input should be a valid integer',
          },
        },
      ],
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = harness.host.item;

      await harness.host.runCommand(WARNINGS_COMMAND);

      assert.strictEqual(harness.controller.restartRequests.length, 1);
      assert.strictEqual(harness.host.errorMessages.length, 1);
      assert.strictEqual(
        harness.host.errorMessages[0].message,
        'KubeCoder restart failed: .kubecoder/config.yaml is invalid — manifest failed ' +
          'validation: ports.0.port: input should be a valid integer'
      );
      // Still in recovery, still standing, and never left spinning.
      assert.strictEqual(item.disposed, false);
      assert.strictEqual(item.text, RECOVERY_TEXT);
      assert.strictEqual(item.textHistory[item.textHistory.length - 1], RECOVERY_TEXT);
      assert.strictEqual(harness.controller.environmentReads, 1);
    }
  );
});

// ---------------------------------------------------------------------------
// The setup-progress read (slice 155, R1)
// ---------------------------------------------------------------------------

// The entry the controller files when a step of the advisory setup sequence failed
// (P1), as this extension reads it back off the issues channel.
const SETUP_ISSUES = [
  {
    severity: 'warning',
    title: "The environment's setup failed",
    detail: 'apt-get install -y libpq-dev',
  },
];

test('the setup-progress consumer is wired to the worker localhost surface', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    // The harness redirects the port; these are the values extension.js passed, so the
    // production endpoint is pinned rather than bypassed.
    assert.strictEqual(harness.setupConsumerOptions.length, 1);
    assert.strictEqual(harness.setupConsumerOptions[0].host, '127.0.0.1');
    assert.strictEqual(harness.setupConsumerOptions[0].port, 44556);
    assert.strictEqual(harness.setupConsumerOptions[0].path, '/local/setup/events');

    await waitFor(() => harness.worker.setupRequests.length >= 1);
    assert.deepStrictEqual(harness.worker.setupRequests, ['/local/setup/events']);
  });
});

// THE REPORTED CASE: the window activates while advisory setup is still running, so
// the activation read finds no issues and builds nothing — "I don't get a warning in VS
// Code". The step then fails minutes later, and the surface an activation read on those
// issues would have built is what the operator gets: the item, its command, and the
// notification that tells them rather than leaving them to notice a status bar.
test('a setup failure landing after activation stands the surface up from nothing', async () => {
  await withHarness(
    {
      environmentResponses: [
        { status: 200, body: environmentBody([]) },
        { status: 200, body: environmentBody(SETUP_ISSUES) },
      ],
    },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.controller.environmentReads === 1);
      await sleep(25);
      assert.strictEqual(harness.host.item, null, 'activation built nothing, as reported');
      assert.strictEqual(harness.host.notifications.length, 0);

      harness.pushSetupPhase('finished');
      await waitFor(() => harness.host.item !== null);

      const item = harness.host.item;
      assert.strictEqual(item.text, WARNING_TEXT);
      assert.strictEqual(item.command, WARNINGS_COMMAND);
      assert.strictEqual(item.name, 'KubeCoder Environment Warnings');
      assert.strictEqual(item.backgroundColor.id, 'statusBarItem.warningBackground');
      assert.strictEqual(item.shown, 1);
      assert.strictEqual(
        item.tooltip,
        'Warning: ' + SETUP_ISSUES[0].title + ' — ' + SETUP_ISSUES[0].detail
      );
      assert.strictEqual(harness.host.notifications.length, 1);
      assert.deepStrictEqual(harness.host.notifications[0].buttons, ['Restart']);
      assert.ok(
        harness.host.commandRegistrations.some((entry) => entry.id === WARNINGS_COMMAND),
        'the flow the item and the notification point at must be registered'
      );
      assert.strictEqual(harness.controller.environmentReads, 2);
    }
  );
});

// The level's other arm: a window that comes up on a pod whose setup already finished
// reads the phase off its first frame. Both reads then land in one activation, and what
// they build is ONE surface — not a second item and a second notification over it.
test('a window that connects after setup finished takes the read and builds one surface', async () => {
  await withHarness(
    { setupPhase: 'finished', environmentResponses: withIssues() },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.controller.environmentReads === 2);
      await sleep(25);

      assert.strictEqual(harness.host.statusBarItems.length, 1);
      assert.strictEqual(harness.host.notifications.length, 1);
      assert.strictEqual(
        harness.host.commandRegistrations.filter((entry) => entry.id === WARNINGS_COMMAND).length,
        1
      );
      assert.strictEqual(harness.host.item.text, WARNING_TEXT);
    }
  );
});

// The two reads are serialized, so the later one is the one the surface ends on. Here
// the activation read is held open and answers the pod as it was BEFORE the failure:
// were it allowed to run alongside and land last, the surface would revert to what the
// operator complained about — nothing on screen.
test('the setup-finished read is never overtaken by the activation read it followed', async () => {
  await withHarness(
    {
      setupPhase: 'finished',
      environmentResponses: [
        { status: 200, body: environmentBody([]), delayMs: 120 },
        { status: 200, body: environmentBody(SETUP_ISSUES) },
      ],
    },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.controller.environmentReads === 2, 3000);
      await waitFor(() => harness.host.item !== null);
      // Past the held read's own answer: the assertion is that it did not land last.
      await sleep(250);

      assert.strictEqual(harness.host.item.text, WARNING_TEXT);
      assert.strictEqual(harness.host.item.disposed, false);
      assert.strictEqual(harness.host.statusBarItems.length, 1);
      assert.strictEqual(harness.host.notifications.length, 1);
    }
  );
});

// A surface activation already built is rebuilt in place, never doubled: one item, one
// notification, and the fresh list is what it shows.
test('the setup-finished read rebuilds a standing surface rather than doubling it', async () => {
  await withHarness(
    {
      environmentResponses: [
        { status: 200, body: environmentBody(ISSUES) },
        { status: 200, body: environmentBody(MORE_ISSUES) },
      ],
    },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = harness.host.item;
      assert.strictEqual(item.text, WARNING_TEXT);

      harness.pushSetupPhase('finished');
      await waitFor(() => item.text === MORE_TEXT);

      assert.strictEqual(item.disposed, false);
      assert.strictEqual(item.backgroundColor.id, 'statusBarItem.errorBackground');
      assert.strictEqual(harness.host.statusBarItems.length, 1);
      assert.strictEqual(harness.host.notifications.length, 1);
      assert.strictEqual(
        harness.host.commandRegistrations.filter((entry) => entry.id === WARNINGS_COMMAND).length,
        1
      );
    }
  );
});

// And it leaves no item standing when the fresh list is empty — the surface says what
// the environment reports now, not what it reported at activation.
test('the setup-finished read retires a standing item on an empty fresh list', async () => {
  await withHarness(
    {
      environmentResponses: [
        { status: 200, body: environmentBody(ISSUES) },
        { status: 200, body: environmentBody([]) },
      ],
    },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.host.item !== null);

      harness.pushSetupPhase('finished');
      await waitFor(() => harness.host.item.disposed === true);
      assert.strictEqual(harness.host.statusBarItems.length, 1);
    }
  );
});

// A surface stood up a second time — the operator restarted on the activation read, the
// post-restart re-read found nothing and retired the item, and setup then failed — gets
// a fresh item and a fresh notification over the SAME command registration: the id is
// registered once per activation, because registering it twice throws.
test('a surface stood up again after retirement reuses its one command registration', async () => {
  await withHarness(
    {
      environmentResponses: [
        { status: 200, body: environmentBody(ISSUES) },
        { status: 200, body: environmentBody([]) },
        { status: 200, body: environmentBody(SETUP_ISSUES) },
      ],
      restartResponses: [ACCEPTED],
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined, undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      await harness.host.runCommand(WARNINGS_COMMAND);
      assert.strictEqual(harness.host.item.disposed, true);

      harness.pushSetupPhase('finished');
      await waitFor(() => harness.host.statusBarItems.length === 2);

      const rebuilt = harness.host.statusBarItems[1];
      assert.strictEqual(rebuilt.text, WARNING_TEXT);
      assert.strictEqual(rebuilt.command, WARNINGS_COMMAND);
      assert.strictEqual(rebuilt.shown, 1);
      assert.strictEqual(rebuilt.disposed, false);
      assert.strictEqual(harness.host.notifications.length, 2);
      assert.strictEqual(
        harness.host.commandRegistrations.filter((entry) => entry.id === WARNINGS_COMMAND).length,
        1
      );
    }
  );
});

// The two writers to the item can meet: this read can land while the restart flow is
// waiting on its POST, and a read that returned an empty list retires the item on a
// fresher truth than the flow holds. The flow then has nothing to present on, and that
// is an outcome rather than a failure: it finishes without a reported error, and with
// nothing on the re-read it leaves the surface down.
test('a setup-finished read landing inside the restart flow retires the item, and the flow does not fail', async () => {
  await withHarness(
    {
      environmentResponses: [
        { status: 200, body: environmentBody(ISSUES) },
        { status: 200, body: environmentBody([]) },
        { status: 200, body: environmentBody([]) },
      ],
      restartResponses: [ACCEPTED],
      // Hold the restart open so the read lands inside the flow.
      restartDelayMs: 150,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = harness.host.item;

      const flow = harness.host.runCommand(WARNINGS_COMMAND);
      await waitFor(() => harness.controller.restartRequests.length === 1);
      harness.pushSetupPhase('finished');
      await waitFor(() => item.disposed === true);
      await flow;

      assert.strictEqual(harness.host.logMatching('restart flow failed').length, 0);
      assert.strictEqual(harness.host.errorMessages.length, 0);
      assert.strictEqual(harness.host.statusBarItems.length, 1);
      assert.strictEqual(harness.controller.environmentReads, 3);
    }
  );
});

// EXACTLY ONE FURTHER READ, AND NO SCHEDULE. The consumer speaks once and stops itself,
// so the level being redelivered on a reconnect cannot take a second read — and nothing
// polls, retries or re-reads afterwards.
test('the setup-finished read is one read and starts no schedule', async () => {
  await withHarness(
    {
      environmentResponses: [
        { status: 200, body: environmentBody([]) },
        { status: 200, body: environmentBody(SETUP_ISSUES) },
      ],
    },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.controller.environmentReads === 1);

      harness.pushSetupPhase('finished');
      await waitFor(() => harness.controller.environmentReads === 2);

      // A second transition frame, a dropped stream, and time: none of them is a
      // second read, and the dropped stream draws no reconnect either.
      harness.pushSetupPhase('finished');
      harness.endSetupStreams();
      await sleep(700);

      assert.strictEqual(harness.controller.environmentReads, 2);
      assert.strictEqual(harness.worker.setupRequests.length, 1);
      assert.strictEqual(harness.host.notifications.length, 1);
      assert.strictEqual(harness.host.statusBarItems.length, 1);
    }
  );
});

// Advisory setup that never leaves `running` reads nothing and changes nothing on
// screen — the window is exactly the one slice 120 shipped.
test('a setup sequence still running takes no read at all', async () => {
  await withHarness({ environmentResponses: [{ status: 200, body: environmentBody([]) }] }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.worker.setupRequests.length >= 1);
    await sleep(300);

    assert.strictEqual(harness.controller.environmentReads, 1);
    assert.strictEqual(harness.host.item, null);
    assert.strictEqual(harness.host.notifications.length, 0);
  });
});

// A failure on this path is logged and nothing else: no error put in front of the
// operator, no surface built, and the credential is not in the naming.
test('a failed setup-finished read is logged, never reported', async () => {
  await withHarness(
    {
      environmentResponses: [
        { status: 200, body: environmentBody([]) },
        { status: 503, body: { type: 'service-unavailable', title: 'Unavailable' } },
      ],
    },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.controller.environmentReads === 1);

      harness.pushSetupPhase('finished');
      await waitFor(() => harness.host.logMatching('setup-finished read failed:').length === 1);

      assert.strictEqual(harness.host.item, null);
      assert.strictEqual(harness.host.errorMessages.length, 0);
      assert.strictEqual(harness.host.notifications.length, 0);
      for (const line of harness.host.logLines) {
        assert.ok(!line.includes(TOKEN), line);
      }
    }
  );
});

// A pod that handed this window no controller config cannot be read on this path
// either: the three variables are baked into the pod, so nothing about that state
// changed while setup ran.
test('an unconfigured pod reads nothing when setup finishes', async () => {
  await withHarness(
    { env: { KUBECODER_ENV_TOKEN: undefined }, setupPhase: 'finished' },
    async (harness) => {
      await harness.activate();
      await waitFor(
        () => harness.host.logMatching('advisory setup finished, no issues read:').length === 1
      );

      assert.strictEqual(harness.controller.environmentReads, 0);
      assert.strictEqual(harness.host.item, null);
    }
  );
});

test('teardown stops the setup-progress consumer', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.worker.setupRequests.length >= 1);

    // Drop the stream so the consumer is mid-reconnect-loop when it is disposed — a
    // stopped consumer that only looked stopped would dial again below.
    harness.endSetupStreams();
    await waitFor(() => harness.worker.setupRequests.length >= 2);

    harness.disposeExtension();
    const dialsAtTeardown = harness.worker.setupRequests.length;
    await sleep(700);

    assert.strictEqual(harness.worker.setupRequests.length, dialsAtTeardown);
  });
});

// ---------------------------------------------------------------------------
// The palette commands' host halves
// ---------------------------------------------------------------------------

test('Start Claude Session launches its command as the panel own process', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    await harness.host.runCommand('kubecoder.startSession');

    const terminal = harness.host.liveTerminals[0];
    assert.strictEqual(terminal.creationOptions.shellPath, 'kc');
    assert.deepStrictEqual(terminal.creationOptions.shellArgs, [
      'session',
      '--ui',
      '--attach',
      '--omit-current-folder',
    ]);
    assert.strictEqual(terminal.creationOptions.isTransient, true);
    // A launched panel is not a shell: nothing is typed into it.
    assert.deepStrictEqual(terminal.sentText, []);
    assert.strictEqual(terminal.shown.length, 1);
    // The negative that keeps the entry out of the task migration (slice 131, R1): an
    // attach is not a task, and its tab has to close when the session ends.
    assert.deepStrictEqual(harness.host.executedTasks, []);

    // The launch id rides this panel's OWN env block (slice 131, R2) and is minted per
    // press, because it identifies one panel rather than the window.
    const launchId = terminal.creationOptions.env.KUBECODER_VSCODE_LAUNCH_ID;
    assert.ok(launchId, 'the panel must carry a launch id');
    await harness.host.runCommand('kubecoder.startSession');
    assert.notStrictEqual(
      harness.host.liveTerminals[1].creationOptions.env.KUBECODER_VSCODE_LAUNCH_ID,
      launchId
    );

    // Never the window-wide collection, which VS Code replays into every terminal in
    // the window: a frame carrying a minted id is trusted as having come from the
    // panel it was minted for, so no other process may inherit it.
    assert.deepStrictEqual(
      harness.windowEnvironment.map((entry) => entry.name),
      ['KUBECODER_VSCODE_WINDOW_ID']
    );
  });
});

// R2, end to end across the seam: the panel is opened with an id, the frame its own
// `kc` emits carries that id back, and the restore that opened a second panel and a
// second tmux client on the same session now dedupes against it.
test('a session started from the palette is recorded against its panel', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();
    await waitFor(() => harness.worker.eventRequests.length >= 1);

    await harness.host.runCommand('kubecoder.startSession');
    const panel = harness.host.liveTerminals[0];
    const launchId = panel.creationOptions.env.KUBECODER_VSCODE_LAUNCH_ID;
    // The panel carries no session name: the picker inside it decides which session it
    // lands on, which is the whole reason the identity has to come back on a frame.
    assert.strictEqual(panel.creationOptions.env.KUBECODER_VSCODE_SESSION_NAME, undefined);

    harness.pushSignal({
      name: 'claude-7',
      cwd: '/work/repo',
      windowId: harness.windowId,
      launchId,
    });
    await waitFor(
      () => harness.host.logMatching('recorded against launched panel').length === 1
    );
    // The frame itself opens nothing — the panel it names is the one already on screen.
    assert.strictEqual(harness.host.liveTerminals.length, 1);

    // The session is live by the time the operator runs the restore, which is exactly
    // the sequence that used to double-open it.
    harness.worker.sessions = {
      status: 200,
      body: { sessions: [runningSession('claude-7', '/work/repo')] },
    };
    await harness.host.runCommand('kubecoder.restoreSessions');
    assert.strictEqual(harness.worker.sessionReads, 2);
    assert.strictEqual(harness.host.liveTerminals.length, 1);

    // A recorded identity is only as live as its panel: with the panel gone, the
    // restore that should legitimately re-open that session does.
    panel.dispose();
    await harness.host.runCommand('kubecoder.restoreSessions');
    assert.deepStrictEqual(
      harness.host.liveTerminals.map(
        (terminal) => terminal.creationOptions.env.KUBECODER_VSCODE_SESSION_NAME
      ),
      ['claude-7']
    );
  });
});

test('a frame carrying a launch id this window did not mint opens as any other', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();
    await waitFor(() => harness.worker.eventRequests.length >= 1);

    // Another window's Start Claude Session. Its window-id mint failed, so the frame is
    // addressed to nobody and this window accepts it — the documented fail-open cost of
    // a failed mint, which the launch id neither creates nor rescues.
    harness.pushSignal({
      name: 'another-window',
      cwd: '/work/repo',
      launchId: 'launch-minted-elsewhere',
    });
    await waitFor(() => harness.host.liveTerminals.length === 1);

    assert.strictEqual(
      harness.host.liveTerminals[0].creationOptions.env.KUBECODER_VSCODE_SESSION_NAME,
      'another-window'
    );
    assert.strictEqual(harness.host.logMatching('recorded against launched panel').length, 0);
  });
});

test('a project verb with no resolvable primary repository reports and runs nothing', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    await harness.host.runCommand('kubecoder.projectBuild');

    assert.strictEqual(harness.host.errorMessages.length, 1);
    assert.match(
      harness.host.errorMessages[0].message,
      /^KubeCoder: cannot locate this environment's primary repository — /
    );
    assert.deepStrictEqual(harness.host.errorMessages[0].buttons, []);
    assert.strictEqual(harness.host.liveTerminals.length, 0);
    assert.deepStrictEqual(harness.host.executedTasks, []);
  });
});

// The palette handler wraps no catch around the repo-dir guard, so a repo path that cannot
// be stat-ed at all (here a symlink loop) has to come back as the repo-dir report rather
// than a rejected command — VS Code answers that with its own generic failed toast.
test('a project verb reports an unreadable primary repository rather than failing the command', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-ext-'));
  try {
    const repo = path.join(root, 'KubeCoderTestRepo');
    fs.symlinkSync(repo, repo);
    const envJson = path.join(root, 'env.json');
    fs.writeFileSync(envJson, JSON.stringify({ repoDirs: ['KubeCoderTestRepo'] }));

    await withHarness(
      { env: { KUBECODER_ENV_JSON: envJson, KUBECODER_WORK_ROOT: root } },
      async (harness) => {
        await harness.activate();
        await harness.settle();

        await harness.host.runCommand('kubecoder.projectBuild');

        assert.strictEqual(harness.host.errorMessages.length, 1);
        assert.match(
          harness.host.errorMessages[0].message,
          /^KubeCoder: cannot locate this environment's primary repository — /
        );
        assert.match(harness.host.errorMessages[0].message, /could not be read/);
        assert.deepStrictEqual(harness.host.executedTasks, []);
        assert.strictEqual(harness.host.liveTerminals.length, 0);
      }
    );
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('a project verb runs as the ruled task in the resolved primary repository', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-ext-'));
  try {
    const repo = path.join(root, 'KubeCoderTestRepo');
    fs.mkdirSync(path.join(repo, '.kubecoder'), { recursive: true });
    fs.writeFileSync(path.join(repo, '.kubecoder', 'project.yaml'), 'components: {}\n');
    const envJson = path.join(root, 'env.json');
    fs.writeFileSync(envJson, JSON.stringify({ repoDirs: ['KubeCoderTestRepo'] }));

    await withHarness(
      { env: { KUBECODER_ENV_JSON: envJson, KUBECODER_WORK_ROOT: root } },
      async (harness) => {
        await harness.activate();
        await harness.settle();

        await harness.host.runCommand('kubecoder.projectBuild');

        assert.strictEqual(harness.host.executedTasks.length, 1);
        const task = harness.host.executedTasks[0];
        assert.deepStrictEqual(task.definition, { type: 'shell' });
        assert.strictEqual(task.scope, TaskScope.Workspace);
        assert.strictEqual(task.name, 'kc project build');
        assert.strictEqual(task.source, 'KubeCoder');
        assert.strictEqual(task.execution.commandLine, 'kc project build');
        assert.strictEqual(task.execution.options.cwd, repo);
        // The ruling, whole: no problem matchers, and the presentation that keeps a
        // finished build's output standing in the verb's own terminal.
        assert.deepStrictEqual(task.problemMatchers, []);
        assert.deepStrictEqual(task.presentationOptions, {
          panel: TaskPanelKind.Dedicated,
          reveal: TaskRevealKind.Always,
          focus: true,
          showReuseMessage: false,
        });
        // The instrument changed: the verb opens no terminal of its own any more, so
        // nothing is typed into a shell.
        assert.strictEqual(harness.host.liveTerminals.length, 0);
        assert.strictEqual(harness.host.errorMessages.length, 0);
      }
    );
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('accepting the absent-manifest offer writes the starter file and opens it', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-ext-'));
  try {
    const repo = path.join(root, 'KubeCoderTestRepo');
    fs.mkdirSync(repo, { recursive: true });
    const envJson = path.join(root, 'env.json');
    fs.writeFileSync(envJson, JSON.stringify({ repoDirs: ['KubeCoderTestRepo'] }));
    const target = path.join(repo, '.kubecoder', 'project.yaml');

    await withHarness(
      { env: { KUBECODER_ENV_JSON: envJson, KUBECODER_WORK_ROOT: root } },
      async (harness) => {
        await harness.activate();
        await harness.settle();

        harness.host.errorResponses = ['Create project.yaml'];
        await harness.host.runCommand('kubecoder.projectBuild');

        assert.strictEqual(fs.existsSync(target), true);
        assert.deepStrictEqual(harness.host.openedDocuments, [target]);
        assert.strictEqual(harness.host.shownDocuments.length, 1);
        // The offer replaces the run: the verb's task never ran.
        assert.deepStrictEqual(harness.host.executedTasks, []);
        assert.strictEqual(harness.host.liveTerminals.length, 0);
      }
    );
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

// The Stop entry (slice 152, R4/R5). The modal is where the confirmation lives, so the
// wiring claim is that nothing is issued until the button is pressed. The dialog's copy
// is pinned in commands.test.js; the display name it carries comes from a live file this
// harness does not own, so only its shape is asserted here.
test('Stop asks first, and a cancelled dialog stops nothing', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    harness.host.modalResponses = [undefined];
    await harness.host.runCommand(STOP_COMMAND);

    assert.strictEqual(harness.host.modals.length, 1);
    assert.match(harness.host.modals[0].message, /^Stop environment ".+"\?$/);
    assert.deepStrictEqual(harness.host.modals[0].buttons, ['Stop']);
    assert.deepStrictEqual(harness.controller.stopRequests, []);
    assert.strictEqual(harness.host.errorMessages.length, 0);
  });
});

test("a confirmed Stop POSTs this environment's stop route, request-less", async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    harness.host.modalResponses = ['Stop'];
    await harness.host.runCommand(STOP_COMMAND);

    assert.deepStrictEqual(harness.controller.stopRequests, [
      { url: '/environments/kubecodertestrepo-a1b2c3/stop', body: '' },
    ]);
    assert.strictEqual(
      harness.controller.authorizations[harness.controller.authorizations.length - 1],
      'Bearer ' + TOKEN
    );
    assert.strictEqual(harness.host.errorMessages.length, 0);
  });
});

// R9's rule at this surface too: a refusal reaches the operator as the controller's own
// title and detail, never as a bare status code.
test('a refused Stop is reported with the controller title and detail', async () => {
  await withHarness(
    {
      stopResponses: [
        {
          status: 409,
          body: {
            type: 'conflict',
            title: 'Environment is not running',
            detail: 'the environment is already stopped',
          },
        },
      ],
    },
    async (harness) => {
      await harness.activate();
      await harness.settle();

      harness.host.modalResponses = ['Stop'];
      await harness.host.runCommand(STOP_COMMAND);

      assert.strictEqual(harness.host.errorMessages.length, 1);
      assert.strictEqual(
        harness.host.errorMessages[0].message,
        'KubeCoder stop failed: Environment is not running — the environment is already stopped'
      );
    }
  );
});

// The entry is registered unconditionally, so its precondition is checked when it runs:
// an outdated or broken pod reports which variable it is missing and dials nothing —
// and never asks a question it could not act on.
test('Stop on an unconfigured pod reports the missing variable and asks nothing', async () => {
  await withHarness({ env: { KUBECODER_ENV_TOKEN: undefined } }, async (harness) => {
    await harness.activate();
    await harness.settle();

    await harness.host.runCommand(STOP_COMMAND);

    assert.strictEqual(harness.host.modals.length, 0);
    assert.deepStrictEqual(harness.controller.stopRequests, []);
    assert.strictEqual(harness.host.errorMessages.length, 1);
    assert.strictEqual(
      harness.host.errorMessages[0].message,
      'KubeCoder stop failed: the controller is not configured for this pod: ' +
        'KUBECODER_ENV_TOKEN unset (broken or outdated pod)'
    );
    for (const line of harness.host.logLines) {
      assert.ok(!line.includes(TOKEN), line);
    }
  });
});

// ---------------------------------------------------------------------------
// The viewer-presence reporter (slice 108)
// ---------------------------------------------------------------------------

test('the viewer reporter is wired to the worker localhost surface', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    // The harness redirects the port; these are the values extension.js passed.
    const options = harness.viewerOptions[0];
    assert.strictEqual(options.host, '127.0.0.1');
    assert.strictEqual(options.port, 44556);
    assert.strictEqual(options.path, '/local/viewers');
    assert.strictEqual(options.timeoutMs, 1500);
    // The ruled 5s heartbeat is lib/viewers.js's own, not a second home for it here.
    assert.strictEqual(options.intervalMs, undefined);

    // Activation reports at once rather than one heartbeat late. This window has no
    // panels open yet, and an empty snapshot claims nothing.
    await waitFor(() => harness.worker.viewerReports.length >= 1);
    assert.deepStrictEqual(harness.worker.viewerReports[0], { pids: [] });
  });
});

// The production immediacy path: nothing is fired by hand here — opening the panel is
// what makes the host announce it, which is what claims its pid inside the beat rather
// than up to five seconds late.
test('a panel this window opens is claimed as soon as the host announces it', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.worker.viewerReports.length >= 1);
    assert.deepStrictEqual(harness.worker.viewerReports[0], { pids: [] });

    await harness.host.runCommand('kubecoder.startSession');
    const panel = harness.host.liveTerminals[0];
    await waitFor(() => harness.worker.viewerReports.length >= 2);
    assert.deepStrictEqual(harness.worker.viewerReports.at(-1), { pids: [panel.pid] });
  });
});

// The wiring half of the reaction bound (slice 145): a panel is handed to the reporter as
// an identity plus a read, and the read is taken once — a window left open for weeks
// holds one reaction per open panel rather than one per panel per heartbeat.
test('a panel is read for its pid once, however many reports name it', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    await harness.host.runCommand('kubecoder.startSession');
    const panel = harness.host.liveTerminals[0];
    await waitFor(() => harness.worker.viewerReports.some((r) => r.pids.includes(panel.pid)));

    const seen = harness.worker.viewerReports.length;
    harness.host.openTerminal(panel);
    harness.host.openTerminal(panel);
    await waitFor(() => harness.worker.viewerReports.length >= seen + 2);
    assert.strictEqual(panel.processIdReads, 1);
    assert.deepStrictEqual(harness.worker.viewerReports.at(-1), { pids: [panel.pid] });
  });
});

// A panel whose process never reported a pid leaves its read hanging forever, and the
// window's report must go out without it: a report naming nothing claims nothing, and
// six of those detach every panel the window has open.
test('a panel whose pid never answers does not silence the window', async () => {
  const sessions = {
    status: 200,
    body: { sessions: [runningSession('claude', '/work/repo')] },
  };
  const workspaceFolders = [{ name: 'repo', uri: { fsPath: '/work/repo' } }];
  await withHarness({ sessions, workspaceFolders }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.liveTerminals.length === 1);
    const live = harness.host.liveTerminals[0];
    await waitFor(() => harness.worker.viewerReports.some((r) => r.pids.includes(live.pid)));

    const seen = harness.worker.viewerReports.length;
    harness.host.nextProcessId = new Promise(() => {});
    await harness.host.runCommand('kubecoder.startSession');
    // Bounded by the reporter's own 1500ms read timeout, which is the wiring under test.
    await waitFor(() => harness.worker.viewerReports.length > seen, 5000);
    assert.deepStrictEqual(harness.worker.viewerReports.at(-1), { pids: [live.pid] });
  });
});

test('a report claims both kinds of panel, and a closed panel drops out of the next', async () => {
  const sessions = {
    status: 200,
    body: { sessions: [runningSession('claude', '/work/repo')] },
  };
  const workspaceFolders = [{ name: 'repo', uri: { fsPath: '/work/repo' } }];
  await withHarness({ sessions, workspaceFolders }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.liveTerminals.length === 1);
    const panel = harness.host.liveTerminals[0];

    // The Start Claude Session panel becomes a tmux client too, and carries a launch id
    // instead of a session name — a reporter keyed on the session marker alone would
    // leave it unclaimed, and an unclaimed client is one the reaper never heals.
    await harness.host.runCommand('kubecoder.startSession');
    const launched = harness.host.liveTerminals[1];
    // Drain the report the host's own open announcement provoked, so the assertions
    // below read the report the fired event produced and not one still in flight.
    await waitFor(() => harness.worker.viewerReports.some((r) => r.pids.includes(launched.pid)));

    // A terminal this extension did not create carries neither identity, so the
    // operator's own shell is never claimed as a viewer.
    const foreign = harness.host.addForeignTerminal();

    let seen = harness.worker.viewerReports.length;
    harness.host.openTerminal(foreign);
    await waitFor(() => harness.worker.viewerReports.length > seen);
    assert.deepStrictEqual(harness.worker.viewerReports.at(-1), {
      pids: [panel.pid, launched.pid],
    });

    seen = harness.worker.viewerReports.length;
    harness.host.closeTerminal(panel);
    await waitFor(() => harness.worker.viewerReports.length > seen);
    assert.deepStrictEqual(harness.worker.viewerReports.at(-1), { pids: [launched.pid] });
  });
});

test('a panel whose process has not started yet is left out of the report', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    const seen = harness.worker.viewerReports.length;
    // Terminal.processId resolves to undefined for a panel with no process of its own:
    // there is no pid to claim, and the report goes out naming nothing rather than not
    // going out.
    harness.host.nextProcessId = Promise.resolve(undefined);
    await harness.host.runCommand('kubecoder.startSession');
    await waitFor(() => harness.worker.viewerReports.length > seen);
    assert.deepStrictEqual(harness.worker.viewerReports.at(-1), { pids: [] });
  });
});

test('teardown stops the heartbeat and unsubscribes the terminal events', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    await harness.host.runCommand('kubecoder.startSession');
    const panel = harness.host.liveTerminals[0];
    await waitFor(() => harness.worker.viewerReports.some((r) => r.pids.includes(panel.pid)));

    harness.disposeExtension();
    const reportsAtTeardown = harness.worker.viewerReports.length;

    // The host firing an event into a torn-down extension reports nothing, and neither
    // does the heartbeat: this window's silence is what the worker's reaper acts on.
    harness.host.openTerminal(panel);
    harness.host.closeTerminal(panel);
    await sleep(200);
    assert.strictEqual(harness.worker.viewerReports.length, reportsAtTeardown);
    assert.ok(harness.host.terminalOpenHandlers.every((entry) => entry.disposed));
    assert.ok(harness.host.terminalCloseHandlers.every((entry) => entry.disposed));
  });
});

// Wiring coverage over extension.ts (slice 131, R4). The real activate() runs against
// the fake VS Code host and real localhost servers (test/support/harness.ts), so what
// is asserted here is what the extension WIRED — what it registered, what it asked the
// host for, what it disposed, and which branch each failure took.
//
// It is not host coverage and must never be read as any: whether a real terminal
// exposes its injected env back, whether a tab closes when its process exits, whether
// a task panel outlives its command — all of that stays in docs/live-verification.md
// and none of it is reachable from here.

import { test } from 'node:test';
import * as assert from 'node:assert';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import type { TerminalOptions } from 'vscode';
import type { EnvIssue, SessionView } from '../contracts/contracts';
import type { AsReceived } from '../lib/plan';
import { withHarness, environmentBody, waitFor, sleep, TOKEN } from './support/harness';
import type { EnvironmentFixture, Harness, ScriptedResponse } from './support/harness';
import { TaskScope, TaskPanelKind, TaskRevealKind } from './support/fake-vscode';
import type { FakeStatusBarItem, FakeTerminal, ScriptedAnswer } from './support/fake-vscode';

// What the registration assertions read off the manifest: the id of a contributed entry,
// which is the half of the manifest contract this file compares against. The other half —
// the titles — is commands.test.ts's, and each file names what it reads.
interface ExtensionManifest {
  contributes: { commands: Array<{ command: string }> };
}

// The manifest is read from the SOURCE tree: the suite runs from the compiled mirror
// under out/, so it sits two levels up rather than one (tsconfig.json). It is required
// rather than imported because that path resolves from the emitted file, not from this
// one.
const manifest: ExtensionManifest = require('../../package.json');

const WARNINGS_COMMAND = 'kubecoder.environmentWarnings';
const STOP_COMMAND = 'kubecoder.stopEnvironment';
const RESTART_COMMAND = 'kubecoder.restartEnvironment';
const SPINNER_TEXT = '$(sync~spin) KubeCoder: restarting';

// One warning, so the item's warning presentation is a single stable string.
const ISSUES: EnvIssue[] = [
  { severity: 'warning', title: 'catalog service "postgres" is not in the catalog' },
];
const WARNING_TEXT = '$(warning) KubeCoder: 1 warning';

// The list a restart resolves back DOWN to ISSUES. A post-restart re-read returning a
// different, non-empty list is the only shape under which the item's rebuild is
// observable at all: an unchanged list rewrites the text that is already standing,
// and an empty one retires the item without rebuilding anything.
const MORE_ISSUES: EnvIssue[] = [
  { severity: 'error', title: 'secret "openbao/app/api-key" is not resolvable' },
  ...ISSUES,
];
const MORE_TEXT = '$(error) KubeCoder: 1 error and 1 warning';

// A live entry as the worker's list carries it, typed AS RECEIVED: this fixture writes
// what goes on the wire, and what the reader does with it is lib/plan.ts's guards' to
// decide — the declaration is what the fields are named after, not a promise about the
// value.
function runningSession(name: string, cwd: string): AsReceived<SessionView> {
  return { name, cwd, state: 'running', mode: 'interactive' };
}

// The env-id the harness hands the pod, and the context keys the two title variables
// resolve through.
const ENV_ID = 'kubecodertestrepo-a1b2c3';
const TITLE_CONTEXT_KEY = 'kubecoder.rootName';
const ENV_NAME_CONTEXT_KEY = 'kubecoder.environmentName';

// The context key the viewer reporter's window probe sets before every report.
const WINDOW_PROBE_CONTEXT_KEY = 'kubecoder.windowProbe';

function isWindowProbe(command: string, args: unknown[]): boolean {
  return command === 'setContext' && args[0] === WINDOW_PROBE_CONTEXT_KEY;
}

// Every command activation executed but the viewer reporter's window probes, which run on
// their own clock.
function commandsBesideProbes(harness: Harness): Array<{ command: string; args: unknown[] }> {
  return harness.host.executedCommands.filter((entry) => !isWindowProbe(entry.command, entry.args));
}

function windowProbes(harness: Harness): number {
  return harness.host.executedCommands.filter((entry) => isWindowProbe(entry.command, entry.args))
    .length;
}

// Every value the title's context key was set to, in order — the window's render trail.
function titleValues(harness: Harness): unknown[] {
  return harness.host.executedCommands
    .filter((entry) => entry.command === 'setContext' && entry.args[0] === TITLE_CONTEXT_KEY)
    .map((entry) => entry.args[1]);
}

// Every value the ${kubecoderEnvironmentName} context key was set to, in order — the
// same render trail as titleValues, for the name-alone variable (slice 174, R2).
function environmentNameValues(harness: Harness): unknown[] {
  return harness.host.executedCommands
    .filter((entry) => entry.command === 'setContext' && entry.args[0] === ENV_NAME_CONTEXT_KEY)
    .map((entry) => entry.args[1]);
}

function titled(label: string): string {
  return label + ' [KubeCoder: ' + ENV_ID + ']';
}

// A directory carrying the name file the way the worker leaves it, for the harness to
// seed the title's first paint from.
function seedEnvNameDir(name: string): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-seed-'));
  fs.writeFileSync(path.join(dir, 'env-name'), name + '\n');
  return dir;
}

// The warning item, which the host hands back only once something has stood one up. The
// accessor is nullable because the item genuinely may not exist yet; every read below is
// of one the test has just waited for, and saying so here makes an unexpectedly absent
// item a failed assertion rather than a TypeError.
function standing(item: FakeStatusBarItem | null): FakeStatusBarItem {
  assert.ok(item);
  return item;
}

// The item's background colour. It is unset for the setup spinner — asserted as such in
// its own tests — so the reads that expect a colour say so.
function backgroundId(item: FakeStatusBarItem): string {
  assert.ok(item.backgroundColor);
  return item.backgroundColor.id;
}

// A panel's OWN env block, which is what carries the injected identity (slice 131, R2)
// and what the window-wide collection must never be handed. TerminalOptions.env is
// optional; a panel this extension opened without one is a mis-wiring, not a read that
// answers undefined.
function panelEnv(terminal: FakeTerminal): NonNullable<TerminalOptions['env']> {
  const env = terminal.creationOptions.env;
  assert.ok(env);
  return env;
}

// ---------------------------------------------------------------------------
// Activation never throws (EX-08)
// ---------------------------------------------------------------------------

test('activation resolves with every wired-up read failing', async () => {
  await withHarness(
    {
      sessions: { status: 500, body: { error: 'worker is unwell' } },
      stateStatus: 503,
    },
    async (harness) => {
      await harness.activate();
      await harness.settle();
      await waitFor(() =>
        harness.warnings.some((line) => line.includes('env-state stream non-200 status 503'))
      );

      assert.deepStrictEqual(harness.host.liveTerminals, []);
      assert.strictEqual(harness.host.item, null);
      assert.strictEqual(harness.host.notifications.length, 0);
      assert.strictEqual(harness.host.outputChannels.length, 1);
      // A stream that answers nothing usable is retried, not given up on and not
      // reported: the window has no other state path.
      assert.strictEqual(harness.host.errorMessages.length, 0);
      // The failure is named, and the credential that was sent is not in the naming.
      for (const line of harness.host.logLines.concat(harness.warnings)) {
        assert.ok(!line.includes(TOKEN), line);
      }
    }
  );
});

test('activation subscribes to nothing when the controller is unconfigured', async () => {
  await withHarness({ env: { KUBECODER_ENV_TOKEN: undefined } }, async (harness) => {
    await harness.activate();
    await harness.settle();

    assert.deepStrictEqual(harness.controller.stateRequests, []);
    assert.deepStrictEqual(harness.controller.otherRequests, []);
    assert.strictEqual(harness.host.item, null);
    assert.strictEqual(
      harness.host.logMatching(
        'environment state not subscribed: the controller is not configured for this pod: KUBECODER_ENV_TOKEN unset'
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
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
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

test('both title context keys are set before either variable is registered', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();

    const executed = commandsBesideProbes(harness);
    assert.deepStrictEqual(
      executed.map((entry) => entry.command),
      ['setContext', 'setContext', 'registerWindowTitleVariable', 'registerWindowTitleVariable']
    );
    // An empty window with no name written: the identity variable is the bracketed
    // suffix alone, and the name variable is the env-id fallback — the name alone, with
    // no lead and no brackets.
    assert.deepStrictEqual(executed[0].args, [
      'kubecoder.rootName',
      '[KubeCoder: kubecodertestrepo-a1b2c3]',
    ]);
    assert.deepStrictEqual(executed[1].args, [
      'kubecoder.environmentName',
      'kubecodertestrepo-a1b2c3',
    ]);
    assert.deepStrictEqual(executed[2].args, ['kubecoderRootName', 'kubecoder.rootName']);
    assert.deepStrictEqual(executed[3].args, [
      'kubecoderEnvironmentName',
      'kubecoder.environmentName',
    ]);
  });
});

// ---------------------------------------------------------------------------
// The window title's display name (slice 071, R4; slice 173, R2; slice 174, R2)
// ---------------------------------------------------------------------------

// The ruled shape: seed from the file, then live from the pushed record — off ONE
// read/frame that feeds both variables, so the two can never disagree about the name.
// The seed is the ONE read of /run/kubecoder/env-name this extension makes — it
// populates the first paint, before any frame has arrived — and the pushed record owns
// the name from the first frame on, which is how a `kc env rename` reaches the title bar
// with no file watch.
test('the title is seeded from the env-name file and then lives on the pushed record', async () => {
  const envNameDir = seedEnvNameDir('Seeded Name');
  const workspaceFolders = [{ name: 'repo', uri: { fsPath: '/work/repo' } }];
  try {
    await withHarness({ envNameDir, workspaceFolders }, async (harness) => {
      await harness.activate();
      assert.deepStrictEqual(titleValues(harness), [titled('Seeded Name')]);
      assert.deepStrictEqual(environmentNameValues(harness), ['Seeded Name']);

      // The snapshot the stream opens on carries the name, and it takes the title over.
      await harness.settleState();
      assert.strictEqual(titleValues(harness).at(-1), titled('Test Repo'));
      assert.strictEqual(environmentNameValues(harness).at(-1), 'Test Repo');

      harness.pushEnvState({ ...environmentBody([]), name: 'Renamed Env' });
      await waitFor(() => titleValues(harness).at(-1) === titled('Renamed Env'));
      assert.strictEqual(environmentNameValues(harness).at(-1), 'Renamed Env');

      // A frame that leaves the name where it stands renders nothing again: the title is
      // re-set when it moves, not once per pushed frame — and the memo gating that skip
      // covers both variables, since one name feeds them both.
      const rendered = titleValues(harness).length;
      harness.pushEnvState({ ...environmentBody(ISSUES), name: 'Renamed Env' });
      await waitFor(() => harness.host.item !== null);
      assert.strictEqual(titleValues(harness).length, rendered);
      assert.strictEqual(environmentNameValues(harness).length, rendered);
    });
  } finally {
    fs.rmSync(envNameDir, { recursive: true, force: true });
  }
});

// The seed's own read, pinned at the source: the directory extension.ts hands `readEnvName`
// is the pod's production one, recorded by the harness before it redirects the read at a
// path the test owns. Without this the redirect would bypass the production path rather
// than stand in for it, and a seed pointed anywhere else would stay green. One entry is
// the whole trail: this is the extension's ONE env-name read.
test('the activation seed reads the production env-name directory once', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    assert.deepStrictEqual(harness.envNameDirs, ['/run/kubecoder']);
  });
});

// `name` is null on the wire when the environment has no display name, and the record is
// authoritative from its first frame: the label falls back to the folder's (and the name
// variable to the env-id) rather than freezing on the name the seed found.
test('a name unset on the wire takes the title back to the folder label', async () => {
  const envNameDir = seedEnvNameDir('Seeded Name');
  const workspaceFolders = [{ name: 'repo', uri: { fsPath: '/work/repo' } }];
  try {
    await withHarness(
      { envNameDir, workspaceFolders, environment: { ...environmentBody([]), name: null } },
      async (harness) => {
        await harness.activate();
        assert.strictEqual(titleValues(harness).at(-1), titled('Seeded Name'));
        assert.strictEqual(environmentNameValues(harness).at(-1), 'Seeded Name');

        await harness.settleState();
        assert.strictEqual(titleValues(harness).at(-1), titled('repo'));
        assert.strictEqual(environmentNameValues(harness).at(-1), ENV_ID);
      }
    );
  } finally {
    fs.rmSync(envNameDir, { recursive: true, force: true });
  }
});

// EX-08: a pod carrying no controller config subscribes to nothing, so there is no record
// to take the name from. That window keeps the seeded name and stops tracking renames —
// the same degradation the warning surface already takes there.
test('a window that subscribes to nothing keeps the seeded name', async () => {
  const envNameDir = seedEnvNameDir('Seeded Name');
  try {
    await withHarness({ envNameDir, env: { KUBECODER_ENV_TOKEN: undefined } }, async (harness) => {
      await harness.activate();
      await harness.settle();

      assert.deepStrictEqual(harness.controller.stateRequests, []);
      assert.deepStrictEqual(titleValues(harness), [titled('Seeded Name')]);
      assert.deepStrictEqual(environmentNameValues(harness), ['Seeded Name']);
    });
  } finally {
    fs.rmSync(envNameDir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------
// Registration and teardown
// ---------------------------------------------------------------------------

test('every contributed command is registered, and only the warning entry is not contributed', async () => {
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);

    const registered = harness.host.commandRegistrations.map((entry) => entry.id);
    const contributed = new Set(manifest.contributes.commands.map((entry) => entry.command));
    for (const id of contributed) {
      assert.ok(registered.includes(id), id + ' is contributed but not registered');
    }
    // The warning surface's command is deliberately NOT in the manifest, so the
    // palette offers no manual entry point into the restart FLOW — the two lifecycle
    // verbs that are contributed, Stop and Restart, are commands of their own.
    assert.deepStrictEqual(
      registered.filter((id) => !contributed.has(id)),
      [WARNINGS_COMMAND]
    );
  });
});

test('teardown disposes what activation created and stops the SSE consumer', async () => {
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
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
    assert.strictEqual(standing(harness.host.item).disposed, true);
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

    // The harness redirects the port; these are the values extension.ts passed, so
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
    assert.strictEqual(panelEnv(first).KUBECODER_VSCODE_SESSION_NAME, 'claude');
    assert.strictEqual(first.creationOptions.shellPath, 'kc');
    assert.deepStrictEqual(first.creationOptions.shellArgs, ['session', 'attach', 'claude']);
    assert.strictEqual(first.creationOptions.isTransient, true);
    // iconPath is a union of the three icon kinds the API takes; the id is the
    // ThemeIcon half's, which is the kind a session panel is opened with.
    const icon = first.creationOptions.iconPath;
    assert.ok(icon && 'id' in icon);
    assert.strictEqual(icon.id, 'sparkle');
    // show(!takeFocus): the first panel takes focus, the rest do not.
    assert.deepStrictEqual(first.shown, [false]);
    assert.strictEqual(panelEnv(second).KUBECODER_VSCODE_SESSION_NAME, 'claude-2');
    assert.deepStrictEqual(second.shown, [true]);
    // Nothing is typed into a session panel — the attach is the panel's own process.
    assert.deepStrictEqual(first.sentText, []);

    // What decides the re-run is planRestore's dedup over the identities read back
    // off the live panels, driven here through the real command. openPanel's own
    // guard is the second line behind it, reached only by the interleaving the test
    // below scripts, and is not what this pins.
    await harness.host.runCommand('kubecoder.restoreSessions');
    assert.strictEqual(harness.worker.sessionReads, 2);
    assert.strictEqual(harness.host.liveTerminals.length, 2);
  });
});

// openPanel's own re-read, the guard behind planRestore's dedup: a panel that appears AFTER
// the plan's snapshot is invisible to the planner, and the create is the last place the window
// can still see it (docs/panel-lifecycle.md). The host opens claude-2's panel while the restore
// is creating claude's — the one moment this suite can reach that window — and the skip is what
// is pinned. Without the guard the restore attaches a SECOND tmux client to claude-2.
test('the restore skips a session whose panel appeared after the plan was made', async () => {
  const sessions = {
    status: 200,
    body: {
      sessions: [runningSession('claude', '/work/repo'), runningSession('claude-2', '/work/repo')],
    },
  };
  await withHarness({ sessions }, async (harness) => {
    let appeared: FakeTerminal | undefined;
    // One-shot: it fires on the plan's first create, and clearing it keeps a create the
    // guard failed to skip from injecting a second panel on top of the failure.
    harness.host.onCreateTerminal = () => {
      harness.host.onCreateTerminal = undefined;
      appeared = harness.host.addSessionTerminal('claude-2');
    };

    await harness.activate();
    await waitFor(
      () => harness.host.logMatching('skipping already-open session panel claude-2').length === 1
    );

    assert.ok(appeared);
    assert.strictEqual(harness.host.liveTerminals.length, 2);
    assert.deepStrictEqual(
      harness.host.liveTerminals.map(
        (terminal) => panelEnv(terminal).KUBECODER_VSCODE_SESSION_NAME
      ),
      ['claude', 'claude-2']
    );
    // A skip and nothing more: unlike the attach's already-open branch, this path leaves the
    // standing panel where the operator left it.
    assert.deepStrictEqual(appeared.shown, []);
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
        (terminal) => panelEnv(terminal).KUBECODER_VSCODE_SESSION_NAME
      ),
      ['from-telegram', 'second']
    );
  });
});

// ---------------------------------------------------------------------------
// The cross-extension attach (slice 181, R26/R27). The desktop extension invokes
// `kubecoder.openSessionPanel` and VS Code routes it across the window's two extension
// hosts; what this file asserts is this side of that call.
// ---------------------------------------------------------------------------

const ATTACH_COMMAND = 'kubecoder.openSessionPanel';

// The caller names a session and nothing else: the folder the panel attaches in is read off
// the worker's own list here, so it is the session's own cwd even where the window holds no
// folder that owns it.
test('the attach command opens the named session in its own folder', async () => {
  const sessions = {
    status: 200,
    body: {
      sessions: [runningSession('claude', '/work/repo'), runningSession('claude-2', '/elsewhere')],
    },
  };
  // A folder set that owns neither session: this path applies no scoping.
  const workspaceFolders = [{ name: 'repo', uri: { fsPath: '/work/other' } }];
  await withHarness({ sessions, workspaceFolders }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.worker.sessionReads === 1);

    await harness.host.runCommand(ATTACH_COMMAND, 'claude-2');

    // The read behind the press is its own, on top of activation's restore.
    assert.strictEqual(harness.worker.sessionReads, 2);
    assert.strictEqual(harness.host.liveTerminals.length, 1);
    const [panel] = harness.host.liveTerminals;
    assert.strictEqual(panelEnv(panel).KUBECODER_VSCODE_SESSION_NAME, 'claude-2');
    assert.strictEqual(panel.creationOptions.shellPath, 'kc');
    assert.deepStrictEqual(panel.creationOptions.shellArgs, ['session', 'attach', 'claude-2']);
    assert.strictEqual(panel.creationOptions.cwd, '/elsewhere');
    assert.strictEqual(panel.creationOptions.isTransient, true);
    // show(!takeFocus): the press is in this window and names this panel, so it takes focus.
    assert.deepStrictEqual(panel.shown, [false]);
  });
});

// A session that already has a panel is answered with that panel: no second panel, and the
// standing one is shown with preserveFocus false — the call that reveals a terminal panel the
// operator hid and focuses this panel inside it. The restore that opened it left the second
// session revealed WITHOUT focus (only index 0 takes focus), so the show the attach adds is
// visible against it rather than restating what restore already did.
test('the attach command focuses the panel a session already has', async () => {
  const sessions = {
    status: 200,
    body: {
      sessions: [runningSession('claude', '/work/repo'), runningSession('claude-2', '/work/repo')],
    },
  };
  await withHarness({ sessions }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.liveTerminals.length === 2);
    const standing = harness.host.liveTerminals[1];
    assert.strictEqual(panelEnv(standing).KUBECODER_VSCODE_SESSION_NAME, 'claude-2');
    assert.deepStrictEqual(standing.shown, [true]);

    await harness.host.runCommand(ATTACH_COMMAND, 'claude-2');

    assert.strictEqual(harness.host.liveTerminals.length, 2);
    assert.deepStrictEqual(standing.shown, [true, false]);
    assert.strictEqual(
      harness.host.logMatching('focusing already-open session panel claude-2').length,
      1
    );
    // The panel the press did not name is left where it was.
    assert.deepStrictEqual(harness.host.liveTerminals[0].shown, [false]);
  });
});

// The standing panel is found on the double-open guard's own identity, so the panel a Start
// Claude Session launch was recorded against — which carries a launch id and no session name —
// is the one the attach focuses. Were the two identities to disagree, this press would open a
// second panel on a session that already has one.
test('the attach command focuses a panel identified by its launch id', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();
    await waitFor(() => harness.worker.eventRequests.length >= 1);

    await harness.host.runCommand('kubecoder.startSession');
    const launched = harness.host.liveTerminals[0];
    const launchId = panelEnv(launched).KUBECODER_VSCODE_LAUNCH_ID;
    assert.ok(launchId);
    harness.pushSignal({
      name: 'claude-7',
      cwd: '/work/repo',
      windowId: harness.windowId,
      launchId,
    });
    await waitFor(() => harness.host.logMatching('recorded against launched panel').length === 1);

    harness.worker.sessions = {
      status: 200,
      body: { sessions: [runningSession('claude-7', '/work/repo')] },
    };
    await harness.host.runCommand(ATTACH_COMMAND, 'claude-7');

    assert.strictEqual(harness.host.liveTerminals.length, 1);
    // The launch's own show() passes no argument; the attach's is the focusing one.
    assert.deepStrictEqual(launched.shown, [undefined, false]);
    assert.strictEqual(
      harness.host.logMatching('focusing already-open session panel claude-7').length,
      1
    );
  });
});

// Everything the attach cannot open: a headless session (no tmux to attach, ever), one that
// is not running, a name the list does not carry — the session ended between the row being
// drawn and the button being pressed — and an argument that is not a name at all. Each opens
// nothing and says so in this extension's own channel; none reaches the operator.
test('the attach command opens nothing it cannot attach', async () => {
  const sessions = {
    status: 200,
    body: {
      sessions: [
        { name: 'programmatic', cwd: '/work/repo', state: 'running', mode: 'headless' },
        { name: 'gone', cwd: '/work/repo', state: 'exited', mode: 'interactive' },
      ],
    },
  };
  await withHarness({ sessions }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.worker.sessionReads === 1);

    for (const name of ['programmatic', 'gone', 'claude-9', '', undefined]) {
      await harness.host.runCommand(ATTACH_COMMAND, name);
    }

    assert.strictEqual(harness.host.liveTerminals.length, 0);
    assert.strictEqual(harness.host.notifications.length, 0);
    assert.strictEqual(
      harness.host.logMatching('to attach').length,
      5,
      'every refusal is named in the output channel'
    );
  });
});

// The localhost read settles [] on every failure mode and never rejects, so a worker that
// cannot answer leaves the press opening nothing rather than surfacing an unhandled
// rejection out of a command the other extension host is awaiting.
test('the attach command survives a worker that will not answer', async () => {
  await withHarness({ sessions: { status: 500, body: {} } }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.worker.sessionReads === 1);

    await harness.host.runCommand(ATTACH_COMMAND, 'claude');

    assert.strictEqual(harness.host.liveTerminals.length, 0);
  });
});

// ---------------------------------------------------------------------------
// The warning surface, driven by the pushed environment state (slice 120, 164)
// ---------------------------------------------------------------------------

// The window holds ONE connection to its own env's state route, bearing the token the
// pod was handed, and takes no read beside it — no timer, no poll, no re-read loop.
test('the window holds one stream on its own env, bearing the per-env token', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settleState();

    assert.deepStrictEqual(harness.controller.stateRequests, [
      '/environments/kubecodertestrepo-a1b2c3/state',
    ]);
    assert.strictEqual(harness.controller.authorizations[0], 'Bearer ' + TOKEN);
    // Nothing dials the one-shot read this stream replaced.
    assert.deepStrictEqual(harness.controller.otherRequests, []);

    await sleep(300);
    assert.strictEqual(harness.controller.stateRequests.length, 1);
    for (const line of harness.host.logLines) {
      assert.ok(!line.includes(TOKEN), line);
    }
  });
});

test('an environment with no issues builds no surface at all', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settleState();

    assert.strictEqual(harness.host.item, null);
    assert.strictEqual(harness.host.notifications.length, 0);
    assert.strictEqual(
      harness.host.commandRegistrations.some((entry) => entry.id === WARNINGS_COMMAND),
      false
    );
  });
});

test('the snapshot on connect stands the item up and fires the notification once', async () => {
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);

    const item = standing(harness.host.item);
    assert.strictEqual(item.text, WARNING_TEXT);
    assert.strictEqual(item.command, WARNINGS_COMMAND);
    assert.strictEqual(item.name, 'KubeCoder Environment');
    assert.strictEqual(backgroundId(item), 'statusBarItem.warningBackground');
    assert.strictEqual(item.shown, 1);
    assert.strictEqual(harness.host.notifications.length, 1);
    assert.deepStrictEqual(harness.host.notifications[0].buttons, ['Restart']);
  });
});

test("the notification's Restart button reaches the restart flow", async () => {
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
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
// standing on the issues the snapshot carried.
const ACCEPTED: ScriptedResponse = { status: 202, body: environmentBody(ISSUES) };

// One branch of the flow: the answers scripted for it, and what it must leave behind.
// `restartResponses` and `error` are carried only by the branches that have them.
interface RestartFlowBranch {
  label: string;
  modalResponses: ScriptedAnswer[];
  restartResponses?: ScriptedResponse[];
  restarts: number;
  errors: number;
  error?: string;
}

const RESTART_FLOW_BRANCHES: RestartFlowBranch[] = [
  {
    label: 'a dismissed dialog issues nothing',
    modalResponses: [undefined],
    restarts: 0,
    errors: 0,
  },
  {
    label: 'an accepted restart that changes nothing keeps the item standing',
    modalResponses: ['Restart'],
    restartResponses: [ACCEPTED],
    restarts: 1,
    errors: 0,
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
    errors: 1,
    error: 'KubeCoder restart failed: Secret catalog unavailable',
  },
];

for (const branch of RESTART_FLOW_BRANCHES) {
  test('the spinner never stands: ' + branch.label, async () => {
    await withHarness(
      {
        environment: environmentBody(ISSUES),
        restartResponses: branch.restartResponses || [],
      },
      async (harness) => {
        harness.host.notificationResponses = [undefined];
        harness.host.modalResponses = branch.modalResponses.slice();

        await harness.activate();
        await waitFor(() => harness.host.item !== null);
        const item = standing(harness.host.item);

        await harness.host.runCommand(WARNINGS_COMMAND);

        assert.strictEqual(harness.controller.restartRequests.length, branch.restarts);
        assert.strictEqual(item.disposed, false);
        assert.strictEqual(harness.host.errorMessages.length, branch.errors);
        if (branch.error) {
          assert.strictEqual(harness.host.errorMessages[0].message, branch.error);
        }
        // One dialog, whatever the answer: no branch opens a second.
        assert.strictEqual(harness.host.modals.length, 1);

        // The spinner showed once per restart issued, and never last.
        assert.strictEqual(
          item.textHistory.filter((text) => text === SPINNER_TEXT).length,
          branch.restarts
        );
        assert.strictEqual(item.textHistory[item.textHistory.length - 1], WARNING_TEXT);

        // The one-shot notification fired on the snapshot and nowhere in the flow.
        assert.strictEqual(harness.host.notifications.length, 1);
      }
    );
  });
}

// The route and the request the flow issues, pinned once: this env's own restart route,
// with no body — the mode parameter that used to ride here has no successor.
test('the flow POSTs this environment\'s restart route, request-less', async () => {
  await withHarness(
    { environment: environmentBody(ISSUES), restartResponses: [ACCEPTED] },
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

// An accepted restart re-reads NOTHING: what it did to the environment arrives on the
// stream that was already open, so the flow ends with the call and takes no read.
test('an accepted restart takes no read of its own', async () => {
  await withHarness(
    { environment: environmentBody(ISSUES), restartResponses: [ACCEPTED] },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      await harness.host.runCommand(WARNINGS_COMMAND);

      await sleep(300);
      assert.deepStrictEqual(harness.controller.otherRequests, []);
      assert.strictEqual(harness.controller.stateRequests.length, 1);
      assert.strictEqual(harness.host.notifications.length, 1);
    }
  );
});

// The frame the restart itself causes lands while the flow holds the item, and the
// branch that ends the flow presents THAT — not the state the flow started on. A
// surface still showing the pre-restart list would be a stale warning standing for the
// life of the window.
test('the item ends the flow on the state the restart pushed', async () => {
  await withHarness(
    {
      environment: environmentBody(MORE_ISSUES),
      pushOnRestart: environmentBody(ISSUES),
      restartResponses: [ACCEPTED],
      // Hold the call open so the frame it pushes lands before the flow ends.
      restartDelayMs: 200,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = standing(harness.host.item);
      assert.strictEqual(item.text, MORE_TEXT);

      await harness.host.runCommand(WARNINGS_COMMAND);

      assert.strictEqual(item.disposed, false);
      assert.strictEqual(item.text, WARNING_TEXT);
      assert.strictEqual(item.tooltip, 'Warning: ' + ISSUES[0].title);
      assert.strictEqual(backgroundId(item), 'statusBarItem.warningBackground');
    }
  );
});

// The in-place restarting state is THIS window's own act, so the frames arriving inside
// it — the ones the restart causes included — must not stamp over it. They are held,
// not dropped: the branch that ends the flow presents the freshest of them.
test('a frame landing inside the flow leaves the spinner standing, and lands when it ends', async () => {
  await withHarness(
    {
      environment: environmentBody(ISSUES),
      restartResponses: [ACCEPTED],
      // Hold the restart open so the frame lands inside the flow.
      restartDelayMs: 200,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = standing(harness.host.item);

      const flow = harness.host.runCommand(WARNINGS_COMMAND);
      await waitFor(() => harness.controller.restartRequests.length === 1);
      assert.strictEqual(item.text, SPINNER_TEXT);

      harness.pushEnvState(environmentBody(MORE_ISSUES));
      await sleep(50);
      assert.strictEqual(item.text, SPINNER_TEXT, 'a pushed frame does not stamp over the spinner');

      await flow;
      assert.strictEqual(item.text, MORE_TEXT);
      assert.strictEqual(item.disposed, false);
      assert.strictEqual(harness.host.statusBarItems.length, 1);
      assert.strictEqual(harness.host.notifications.length, 1);
    }
  );
});

// The same held frame, on the title's side of the branch: the restarting state is the
// warning ITEM's and the name is no part of it, so a `kc env rename` landing mid-restart
// reaches the title bar at once rather than waiting for the flow to end. The spinner is
// re-asserted after the render to pin that the title moved while the flow still held the
// item — which is what the render call sitting ABOVE the restart guard buys.
test('a frame landing inside the flow renders the title while the spinner still stands', async () => {
  await withHarness(
    {
      environment: environmentBody(ISSUES),
      restartResponses: [ACCEPTED],
      // Hold the restart open so the frame lands inside the flow.
      restartDelayMs: 200,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = standing(harness.host.item);

      const flow = harness.host.runCommand(WARNINGS_COMMAND);
      await waitFor(() => harness.controller.restartRequests.length === 1);
      assert.strictEqual(item.text, SPINNER_TEXT);

      harness.pushEnvState({ ...environmentBody(ISSUES), name: 'Renamed Mid-Restart' });
      await waitFor(() => titleValues(harness).at(-1) === titled('Renamed Mid-Restart'));
      assert.strictEqual(environmentNameValues(harness).at(-1), 'Renamed Mid-Restart');
      assert.strictEqual(item.text, SPINNER_TEXT, 'the title rendered inside the flow');

      await flow;
      assert.strictEqual(titleValues(harness).at(-1), titled('Renamed Mid-Restart'));
    }
  );
});

// And the same frame carrying nothing retires the item on the flow's own terms: an
// outcome rather than a failure, with no error put in front of the dev.
test('a frame clearing the list inside the flow retires the item without failing it', async () => {
  await withHarness(
    {
      environment: environmentBody(ISSUES),
      restartResponses: [ACCEPTED],
      restartDelayMs: 200,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = standing(harness.host.item);

      const flow = harness.host.runCommand(WARNINGS_COMMAND);
      await waitFor(() => harness.controller.restartRequests.length === 1);
      harness.pushEnvState(environmentBody([]));
      await flow;

      assert.strictEqual(item.disposed, true);
      assert.strictEqual(harness.host.logMatching('restart flow failed').length, 0);
      assert.strictEqual(harness.host.errorMessages.length, 0);
      assert.strictEqual(harness.host.statusBarItems.length, 1);
    }
  );
});

test('a Restart press during a running flow joins it and opens no second dialog', async () => {
  await withHarness(
    {
      environment: environmentBody(ISSUES),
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
      const item = standing(harness.host.item);

      const first = harness.host.runCommand(WARNINGS_COMMAND);
      await waitFor(() => harness.controller.restartRequests.length === 1);
      const second = harness.host.runCommand(WARNINGS_COMMAND);

      // The "joins it" half, asserted on the SECOND press alone: its promise settles
      // only once the running flow has, which taking the item off the spinner marks. A
      // guard handing back a fresh resolved promise instead of the in-flight one returns
      // here with the restart still open and the item still spinning.
      await second;
      assert.strictEqual(item.text, WARNING_TEXT);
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
      environment: environmentBody(ISSUES),
      pushOnRestart: environmentBody([]),
      restartResponses: [ACCEPTED],
      restartDelayMs: 200,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      await harness.host.runCommand(WARNINGS_COMMAND);
      assert.strictEqual(standing(harness.host.item).disposed, true);

      // The startup notification may still be on screen; its button must find the
      // surface gone rather than rebuild it.
      await harness.host.runCommand(WARNINGS_COMMAND);
      assert.strictEqual(harness.host.modals.length, 1);
      assert.strictEqual(harness.controller.restartRequests.length, 1);
      assert.strictEqual(harness.host.statusBarItems.length, 1);
    }
  );
});

// ---------------------------------------------------------------------------
// Recovery mode, and the fix→restart loop against a floor pod (slice 151, R13)
// ---------------------------------------------------------------------------

// The controller's recovery entry: one error whose detail carries the refusal verbatim.
const REFUSAL = "manifest failed validation: tools.0.name: 'dev' is reserved";
const RECOVERY_ISSUES: EnvIssue[] = [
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

function recoveryEnvironment(): EnvironmentFixture {
  return environmentBody(RECOVERY_ISSUES, 'recovery');
}

test('a recovery env stands the surface up saying so, refusal and all', async () => {
  await withHarness({ environment: recoveryEnvironment() }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);

    const item = standing(harness.host.item);
    assert.strictEqual(item.text, RECOVERY_TEXT);
    assert.strictEqual(backgroundId(item), 'statusBarItem.errorBackground');
    assert.ok(item.tooltip);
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
// pod in normal mode — and the environment the controller then pushes has nothing left
// to report. One dialog, one call, and nothing between the press and the recreate.
test('the dev fixes the file and restarts a recovery env back to normal from the IDE', async () => {
  await withHarness(
    {
      environment: recoveryEnvironment(),
      pushOnRestart: environmentBody([]),
      restartResponses: [{ status: 202, body: environmentBody([]) }],
      restartDelayMs: 200,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = standing(harness.host.item);

      await harness.host.runCommand(WARNINGS_COMMAND);

      // The dialog the dev acted on named the mode and quoted the refusal.
      assert.strictEqual(
        harness.host.modals[0].message,
        'Environment "Test Repo" is in recovery mode and reports 1 error.'
      );
      const detail = harness.host.modals[0].detail;
      assert.ok(detail);
      assert.ok(detail.includes(REFUSAL), detail);
      assert.deepStrictEqual(harness.host.modals[0].buttons, ['Restart']);
      assert.strictEqual(harness.host.modals.length, 1);

      assert.deepStrictEqual(harness.controller.restartRequests, [
        { url: '/environments/kubecodertestrepo-a1b2c3/restart', body: '' },
      ]);
      // Normal again with nothing to report: the surface is gone, and no failure was
      // ever put in front of the dev.
      assert.strictEqual(item.disposed, true);
      assert.strictEqual(harness.host.errorMessages.length, 0);
    }
  );
});

// The other side of the same journey: a second bad edit is refused before anything is
// torn down, so the dev keeps the floor pod they are working inside and reads the new
// refusal where they are — the surface still standing, not left spinning.
test('a re-refused fix leaves the recovery surface standing and names the refusal', async () => {
  await withHarness(
    {
      environment: recoveryEnvironment(),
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
      const item = standing(harness.host.item);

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
    }
  );
});

// ---------------------------------------------------------------------------
// A change reaching an attached window (slice 164, R1)
// ---------------------------------------------------------------------------

// The entry the controller files when a step of the advisory setup sequence failed, as
// this extension reads it back off the pushed state.
const SETUP_ISSUES: EnvIssue[] = [
  {
    severity: 'warning',
    title: "The environment's setup failed",
    detail: 'apt-get install -y libpq-dev',
  },
];

// THE REPORTED CASE, and the class R1 closes: the window attaches to an environment with
// nothing to report, so nothing is built. The entry lands minutes later — a setup step
// that failed, a pod the controller now reports as failing, a repo cleanup coming due —
// and the surface an activation read would have built is what the dev gets, without a
// reattach and without a restart: the item, its command, and the notification that tells
// them rather than leaving them to notice a status bar.
test('an entry landing while the window is attached stands the surface up from nothing', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settleState();
    assert.strictEqual(harness.host.item, null, 'nothing to report, nothing built');
    assert.strictEqual(harness.host.notifications.length, 0);

    harness.pushEnvState(environmentBody(SETUP_ISSUES));
    await waitFor(() => harness.host.item !== null);

    const item = standing(harness.host.item);
    assert.strictEqual(item.text, WARNING_TEXT);
    assert.strictEqual(item.command, WARNINGS_COMMAND);
    assert.strictEqual(item.name, 'KubeCoder Environment');
    assert.strictEqual(backgroundId(item), 'statusBarItem.warningBackground');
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
    // Still one connection: a frame is not a reason to re-dial anything.
    assert.strictEqual(harness.controller.stateRequests.length, 1);
    assert.deepStrictEqual(harness.controller.otherRequests, []);
  });
});

// A surface the snapshot already built is rebuilt in place, never doubled: one item, one
// notification, and the fresh list is what it shows.
test('a later frame rebuilds a standing surface rather than doubling it', async () => {
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);
    const item = standing(harness.host.item);
    assert.strictEqual(item.text, WARNING_TEXT);

    harness.pushEnvState(environmentBody(MORE_ISSUES));
    await waitFor(() => item.text === MORE_TEXT);

    assert.strictEqual(item.disposed, false);
    assert.strictEqual(backgroundId(item), 'statusBarItem.errorBackground');
    assert.strictEqual(harness.host.statusBarItems.length, 1);
    assert.strictEqual(harness.host.notifications.length, 1);
    assert.strictEqual(
      harness.host.commandRegistrations.filter((entry) => entry.id === WARNINGS_COMMAND).length,
      1
    );
  });
});

// And it leaves no item standing when the fresh list is empty — the surface says what
// the environment reports now, not what it reported when the window attached.
test('a later frame carrying no issues retires the standing item', async () => {
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);
    const item = standing(harness.host.item);

    harness.pushEnvState(environmentBody([]));
    await waitFor(() => item.disposed === true);
    assert.strictEqual(harness.host.statusBarItems.length, 1);
  });
});

// A surface stood up a second time — the operator restarted, the frame that followed
// found nothing and retired the item, and setup then failed — gets a fresh item and a
// fresh notification over the SAME command registration: the id is registered once per
// activation, because registering it twice throws.
test('a surface stood up again after retirement reuses its one command registration', async () => {
  await withHarness(
    {
      environment: environmentBody(ISSUES),
      pushOnRestart: environmentBody([]),
      restartResponses: [ACCEPTED],
      restartDelayMs: 200,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined, undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      await harness.host.runCommand(WARNINGS_COMMAND);
      assert.strictEqual(standing(harness.host.item).disposed, true);

      harness.pushEnvState(environmentBody(SETUP_ISSUES));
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

// A DROPPED STREAM IS NOT AN EMPTY LIST. Nothing is delivered on a disconnect, so the
// window keeps what it last knew and says nothing to the operator about it; the re-dial
// answers with a fresh snapshot, which is the whole recovery path.
test('a dropped stream keeps the standing surface and re-dials for a fresh snapshot', async () => {
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);
    const item = standing(harness.host.item);

    harness.endStateStreams();
    await waitFor(() => harness.controller.stateRequests.length >= 2, 3000);

    assert.strictEqual(item.disposed, false);
    assert.strictEqual(item.text, WARNING_TEXT);
    assert.strictEqual(harness.host.errorMessages.length, 0);
    assert.strictEqual(harness.host.notifications.length, 1);
    assert.strictEqual(harness.host.statusBarItems.length, 1);
  });
});

// A garbled frame is not an environment reporting nothing: it changes nothing on screen
// and the stream keeps delivering.
test('a frame that is not an environment changes nothing on screen', async () => {
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);
    const item = standing(harness.host.item);

    harness.pushEnvFrame('{"envId":"kubecodertestrepo-a1b2c3","status":"running"}');
    await waitFor(() =>
      harness.warnings.some((line) => line.includes('env-state frame dropped'))
    );
    assert.strictEqual(item.disposed, false);
    assert.strictEqual(item.text, WARNING_TEXT);

    harness.pushEnvState(environmentBody(MORE_ISSUES));
    await waitFor(() => item.text === MORE_TEXT);
    assert.strictEqual(harness.host.statusBarItems.length, 1);
  });
});

test('teardown stops the pushed-state consumer', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settleState();

    // Drop the stream so the consumer is mid-reconnect-loop when it is disposed — a
    // stopped consumer that only looked stopped would dial again below.
    harness.endStateStreams();
    await waitFor(() => harness.controller.stateRequests.length >= 2, 3000);

    harness.disposeExtension();
    const dialsAtTeardown = harness.controller.stateRequests.length;
    await sleep(700);

    assert.strictEqual(harness.controller.stateRequests.length, dialsAtTeardown);
  });
});

// ---------------------------------------------------------------------------
// The status bar says setup is running (slice 164, R2)
// ---------------------------------------------------------------------------

const SETUP_TEXT = '$(sync~spin) KubeCoder: setup running';

// A window is normally opened INTO a pod whose advisory setup is still running — the
// tunnel is a gating step of seconds, an apt-get in the advisory sequence runs for
// minutes — so this is the ordinary attach, not a rare one. It reads the flag off the
// snapshot the stream opens with, which is why it needs no start signal to have seen.
test('a window attaching mid-setup stands the spinner up off the snapshot alone', async () => {
  await withHarness(
    { environment: environmentBody([], 'normal', true) },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.host.item !== null);

      const item = standing(harness.host.item);
      assert.strictEqual(item.text, SETUP_TEXT);
      assert.strictEqual(item.tooltip, 'KubeCoder setup in progress');
      assert.strictEqual(item.backgroundColor, undefined);
      assert.strictEqual(item.shown, 1);
      // Setup running is not something the operator has to be told about.
      assert.strictEqual(harness.host.notifications.length, 0);
    }
  );
});

// It goes away when setup stops, leaving the status bar saying whatever the issue list
// says — here, nothing at all.
test('setup finishing on an environment reporting nothing retires the item', async () => {
  await withHarness(
    { environment: environmentBody([], 'normal', true) },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = standing(harness.host.item);

      harness.pushEnvState(environmentBody([]));
      await waitFor(() => item.disposed === true);

      assert.strictEqual(harness.host.statusBarItems.length, 1);
      assert.strictEqual(harness.host.notifications.length, 0);
    }
  );
});

// The spinner is not an entry into the restart flow: there is no issue list to quote, so
// a press finds nothing to open a dialog on and nothing to send. The empty list retires
// the way in even while the item itself stands.
test('the setup spinner opens no dialog and sends no restart', async () => {
  await withHarness(
    { environment: environmentBody([], 'normal', true) },
    async (harness) => {
      harness.host.modalResponses = ['Restart'];
      await harness.activate();
      await waitFor(() => harness.host.item !== null);

      await harness.host.runCommand(WARNINGS_COMMAND);

      assert.strictEqual(harness.host.modals.length, 0);
      assert.deepStrictEqual(harness.controller.restartRequests, []);
      assert.strictEqual(standing(harness.host.item).text, SETUP_TEXT);
    }
  );
});

// The issue list outranks the spinner, and it is what the operator can act on: the item
// the setup state stood up carries the issues, and the notification fires — a surface
// already standing for setup must not swallow the one thing the dev has to be told.
test('an entry landing under the spinner takes the item over and announces itself', async () => {
  await withHarness(
    { environment: environmentBody([], 'normal', true) },
    async (harness) => {
      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = standing(harness.host.item);
      assert.strictEqual(item.text, SETUP_TEXT);

      harness.pushEnvState(environmentBody(SETUP_ISSUES, 'normal', true));
      await waitFor(() => item.text === WARNING_TEXT);

      assert.strictEqual(item.disposed, false);
      assert.strictEqual(backgroundId(item), 'statusBarItem.warningBackground');
      assert.strictEqual(harness.host.statusBarItems.length, 1);
      assert.strictEqual(harness.host.notifications.length, 1);
      assert.deepStrictEqual(harness.host.notifications[0].buttons, ['Restart']);

      // And the way in came with them: the same item, the same registration.
      harness.host.modalResponses = [undefined];
      await harness.host.runCommand(WARNINGS_COMMAND);
      assert.strictEqual(harness.host.modals.length, 1);
    }
  );
});

// The other way round: the list empties while setup is still running. The item falls
// back to the spinner rather than being retired, and the way into the flow goes with the
// list — a Restart press on a notification still on screen resurrects nothing.
test('a list emptying under a running setup falls back to the spinner, flow retired', async () => {
  await withHarness(
    { environment: environmentBody(ISSUES, 'normal', true) },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];
      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = standing(harness.host.item);
      assert.strictEqual(item.text, WARNING_TEXT);

      harness.pushEnvState(environmentBody([], 'normal', true));
      await waitFor(() => item.text === SETUP_TEXT);

      assert.strictEqual(item.disposed, false);
      assert.strictEqual(item.backgroundColor, undefined);
      await harness.host.runCommand(WARNINGS_COMMAND);
      assert.strictEqual(harness.host.modals.length, 0);
      assert.deepStrictEqual(harness.controller.restartRequests, []);
    }
  );
});

// The restarting state is THIS window's own act and outranks both: a setup-running frame
// arriving inside the flow does not stamp over the spinner it is showing, and the branch
// that ends the flow presents that frame.
test('a setup-running frame inside the restart flow lands only when the flow ends', async () => {
  await withHarness(
    {
      environment: environmentBody(ISSUES),
      restartResponses: [ACCEPTED],
      restartDelayMs: 200,
    },
    async (harness) => {
      harness.host.notificationResponses = [undefined];
      harness.host.modalResponses = ['Restart'];

      await harness.activate();
      await waitFor(() => harness.host.item !== null);
      const item = standing(harness.host.item);

      const flow = harness.host.runCommand(WARNINGS_COMMAND);
      await waitFor(() => harness.controller.restartRequests.length === 1);
      assert.strictEqual(item.text, SPINNER_TEXT);

      harness.pushEnvState(environmentBody([], 'normal', true));
      await sleep(50);
      assert.strictEqual(item.text, SPINNER_TEXT, 'restarting outranks setup running');

      await flow;
      assert.strictEqual(item.text, SETUP_TEXT);
      assert.strictEqual(item.disposed, false);
    }
  );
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
    const launchId = panelEnv(terminal).KUBECODER_VSCODE_LAUNCH_ID;
    assert.ok(launchId, 'the panel must carry a launch id');
    await harness.host.runCommand('kubecoder.startSession');
    assert.notStrictEqual(
      panelEnv(harness.host.liveTerminals[1]).KUBECODER_VSCODE_LAUNCH_ID,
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
    const launchId = panelEnv(panel).KUBECODER_VSCODE_LAUNCH_ID;
    // The frame below carries this id back, so the read has to have found one.
    assert.ok(launchId);
    // The panel carries no session name: the picker inside it decides which session it
    // lands on, which is the whole reason the identity has to come back on a frame.
    assert.strictEqual(panelEnv(panel).KUBECODER_VSCODE_SESSION_NAME, undefined);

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
        (terminal) => panelEnv(terminal).KUBECODER_VSCODE_SESSION_NAME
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
      panelEnv(harness.host.liveTerminals[0]).KUBECODER_VSCODE_SESSION_NAME,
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
// is pinned in commands.test.ts; the display name it carries is the pushed record's own
// (slice 173, R2).
test('Stop asks first, and a cancelled dialog stops nothing', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settleState();

    harness.host.modalResponses = [undefined];
    await harness.host.runCommand(STOP_COMMAND);

    assert.strictEqual(harness.host.modals.length, 1);
    assert.strictEqual(harness.host.modals[0].message, 'Stop environment "Test Repo"?');
    assert.deepStrictEqual(harness.host.modals[0].buttons, ['Stop']);
    assert.deepStrictEqual(harness.controller.stopRequests, []);
    assert.strictEqual(harness.host.errorMessages.length, 0);
  });
});

// The press-time read is off the same record the title renders, so a dialog opened after
// a rename names the environment as it is now rather than as the pod started.
test('the Stop dialog names the environment as the last frame did', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settleState();

    harness.pushEnvState({ ...environmentBody([]), name: 'Renamed Env' });
    await waitFor(() => titleValues(harness).at(-1) === titled('Renamed Env'));

    harness.host.modalResponses = [undefined];
    await harness.host.runCommand(STOP_COMMAND);

    assert.strictEqual(harness.host.modals[0].message, 'Stop environment "Renamed Env"?');
    assert.deepStrictEqual(harness.controller.stopRequests, []);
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

// The Restart entry (slice 174, R1). Stop's twin at this surface: the wiring claim is
// that nothing is issued until the button is pressed. The dialog's copy is pinned in
// commands.test.ts; the display name it carries is the pushed record's own, as Stop's is
// (slice 173, R2).
test('Restart asks first, and a cancelled dialog restarts nothing', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settleState();

    harness.host.modalResponses = [undefined];
    await harness.host.runCommand(RESTART_COMMAND);

    assert.strictEqual(harness.host.modals.length, 1);
    assert.strictEqual(harness.host.modals[0].message, 'Restart environment "Test Repo"?');
    assert.deepStrictEqual(harness.host.modals[0].buttons, ['Restart']);
    assert.deepStrictEqual(harness.controller.restartRequests, []);
    assert.strictEqual(harness.host.errorMessages.length, 0);
  });
});

// A rename's push to the worker is best-effort and its failure is swallowed, while the
// reconcile that lands the new name on the pushed record runs unconditionally ahead of
// it: the file this dialog used to read at press time can be stale where the record is
// not, so both lifecycle dialogs and the title bar name the environment off one source.
test('the Restart dialog names the environment as the last frame did', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settleState();

    harness.pushEnvState({ ...environmentBody([]), name: 'Renamed Env' });
    await waitFor(() => titleValues(harness).at(-1) === titled('Renamed Env'));

    harness.host.modalResponses = [undefined];
    await harness.host.runCommand(RESTART_COMMAND);

    assert.strictEqual(harness.host.modals[0].message, 'Restart environment "Renamed Env"?');
    assert.deepStrictEqual(harness.controller.restartRequests, []);
  });
});

// Pressed before any frame has landed — a stream answering nothing usable is that window
// held open — the dialog carries the activation seed, the value the title's first paint
// renders, rather than falling through to the env id.
test('the Restart dialog falls back to the seeded name before any frame lands', async () => {
  const envNameDir = seedEnvNameDir('Seeded Name');
  try {
    await withHarness({ envNameDir, stateStatus: 503 }, async (harness) => {
      await harness.activate();
      await harness.settle();

      harness.host.modalResponses = [undefined];
      await harness.host.runCommand(RESTART_COMMAND);

      assert.strictEqual(harness.host.modals[0].message, 'Restart environment "Seeded Name"?');
      assert.deepStrictEqual(harness.controller.restartRequests, []);
    });
  } finally {
    fs.rmSync(envNameDir, { recursive: true, force: true });
  }
});

// The environment here reports no issue at all, so the warning surface stands up nothing
// and its own flow would refuse outright — which is exactly the state the palette entry
// exists for: it acts on a healthy environment.
test("a confirmed Restart POSTs this environment's restart route, request-less", async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    assert.strictEqual(harness.host.item, null);
    harness.host.modalResponses = ['Restart'];
    await harness.host.runCommand(RESTART_COMMAND);

    assert.deepStrictEqual(harness.controller.restartRequests, [
      { url: '/environments/kubecodertestrepo-a1b2c3/restart', body: '' },
    ]);
    assert.strictEqual(
      harness.controller.authorizations[harness.controller.authorizations.length - 1],
      'Bearer ' + TOKEN
    );
    assert.strictEqual(harness.host.errorMessages.length, 0);
    assert.strictEqual(harness.host.item, null);
  });
});

// A restart validates before it mutates, so a refusal is the normal non-ok case here: it
// reaches the operator as the controller's own title and detail, never a bare status
// code, while the pod they are working in is still up.
test('a refused Restart is reported with the controller title and detail', async () => {
  await withHarness(
    {
      restartResponses: [
        {
          status: 422,
          body: {
            type: 'validation-error',
            title: 'Environment configuration is invalid',
            detail: 'config.yaml: toolchains[0] is not in the catalog',
          },
        },
      ],
    },
    async (harness) => {
      await harness.activate();
      await harness.settle();

      harness.host.modalResponses = ['Restart'];
      await harness.host.runCommand(RESTART_COMMAND);

      assert.strictEqual(harness.host.errorMessages.length, 1);
      assert.strictEqual(
        harness.host.errorMessages[0].message,
        'KubeCoder restart failed: Environment configuration is invalid — ' +
          'config.yaml: toolchains[0] is not in the catalog'
      );
    }
  );
});

// Registered unconditionally, so its precondition is checked when it runs: an outdated or
// broken pod reports which variable it is missing, dials nothing, and never asks a
// question it could not act on.
test('Restart on an unconfigured pod reports the missing variable and asks nothing', async () => {
  await withHarness({ env: { KUBECODER_ENV_TOKEN: undefined } }, async (harness) => {
    await harness.activate();
    await harness.settle();

    await harness.host.runCommand(RESTART_COMMAND);

    assert.strictEqual(harness.host.modals.length, 0);
    assert.deepStrictEqual(harness.controller.restartRequests, []);
    assert.strictEqual(harness.host.errorMessages.length, 1);
    assert.strictEqual(
      harness.host.errorMessages[0].message,
      'KubeCoder restart failed: the controller is not configured for this pod: ' +
        'KUBECODER_ENV_TOKEN unset (broken or outdated pod)'
    );
    for (const line of harness.host.logLines) {
      assert.ok(!line.includes(TOKEN), line);
    }
  });
});

// The palette entry stands BESIDE the warning surface and drives none of it: an item
// standing on the issues it has keeps saying so while the palette restart runs, so the
// spinner the warning flow raises is never raised from here.
test('a palette Restart leaves the warning surface exactly as it stands', async () => {
  await withHarness({ environment: environmentBody(ISSUES) }, async (harness) => {
    await harness.activate();
    await waitFor(() => harness.host.item !== null);
    const item = standing(harness.host.item);
    assert.strictEqual(item.text, WARNING_TEXT);

    harness.host.modalResponses = ['Restart'];
    await harness.host.runCommand(RESTART_COMMAND);

    assert.deepStrictEqual(harness.controller.restartRequests, [
      { url: '/environments/kubecodertestrepo-a1b2c3/restart', body: '' },
    ]);
    // The dialog was this entry's own, not the warning flow's, which quotes the issue
    // list in its detail and leads with what the environment reports.
    assert.strictEqual(harness.host.modals.length, 1);
    assert.strictEqual(harness.host.modals[0].message, 'Restart environment "Test Repo"?');
    assert.strictEqual(item.textHistory.includes(SPINNER_TEXT), false);
    assert.strictEqual(item.text, WARNING_TEXT);
    assert.strictEqual(item.disposed, false);
  });
});

// ---------------------------------------------------------------------------
// The viewer-presence reporter (slice 108)
// ---------------------------------------------------------------------------

test('the viewer reporter is wired to the worker localhost surface', async () => {
  await withHarness({}, async (harness) => {
    await harness.activate();
    await harness.settle();

    // The harness redirects the port; these are the values extension.ts passed.
    const options = harness.viewerOptions[0];
    assert.strictEqual(options.host, '127.0.0.1');
    assert.strictEqual(options.port, 44556);
    assert.strictEqual(options.path, '/local/viewers');
    assert.strictEqual(options.timeoutMs, 1500);
    // The ruled 5s heartbeat, 8s probe timeout and 3-minute answer horizon are
    // lib/viewers.ts's own, not a second home for them here.
    assert.strictEqual(options.intervalMs, undefined);
    assert.strictEqual(options.probeTimeoutMs, undefined);
    assert.strictEqual(options.answerHorizonMs, undefined);

    // Activation reports at once rather than one heartbeat late. This window has no
    // panels open yet, and an empty snapshot claims nothing.
    await waitFor(() => harness.worker.viewerReports.length >= 1);
    assert.deepStrictEqual(harness.worker.viewerReports[0], { pids: [] });

    // The probe that report waited on is a command the window itself executes.
    const probe = harness.host.executedCommands.find((entry) =>
      isWindowProbe(entry.command, entry.args)
    );
    assert.ok(probe);
    assert.deepStrictEqual(probe.args, [WINDOW_PROBE_CONTEXT_KEY, true]);
  });
});

// The extension host keeps running while its window is gone, so the window's answer is
// what each report waits on: until the window has answered once, neither the heartbeat
// nor the panel open event posts, and the reports wait on the one probe already sent
// rather than sending more.
test('a window that has never answered its probe sends no viewer report', async () => {
  await withHarness({}, async (harness) => {
    let answer: (() => void) | null = null;
    const held = new Promise<void>((resolve) => {
      answer = resolve;
    });
    harness.host.executeCommandAnswer = (command, args) =>
      isWindowProbe(command, args) ? held : undefined;
    await harness.activate();
    await harness.settle();

    await harness.host.runCommand('kubecoder.startSession');
    const panel = harness.host.liveTerminals[0];
    await sleep(200);
    assert.deepStrictEqual(harness.worker.viewerReports, []);
    assert.strictEqual(windowProbes(harness), 1);

    // The window answers inside the probe's bound, and the reports waiting on it go out.
    assert.ok(answer);
    (answer as () => void)();
    await waitFor(() => harness.worker.viewerReports.length >= 1);
    assert.deepStrictEqual(harness.worker.viewerReports.at(-1), { pids: [panel.pid] });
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
    harness.host.nextProcessId = new Promise<number | undefined>(() => {});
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

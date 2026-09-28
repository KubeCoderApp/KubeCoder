import { test } from 'node:test';
import * as assert from 'node:assert';
import type { TaskPanelKind, TaskRevealKind, Terminal } from 'vscode';
import {
  startSessionCommand,
  buildStopDialog,
  stopConfirmed,
  projectTask,
  buildLaunchedCommandOptions,
  buildProjectTaskPresentation,
  launchIdOfTerminal,
  describeCommand,
  resolveWorkRoot,
  PROJECT_COMMANDS,
  START_SESSION_COMMAND,
  START_SESSION_ARGS,
  STOP_COMMAND,
  STOP_COMMAND_TITLE,
  buildRestartCommandDialog,
  restartCommandConfirmed,
  RESTART_COMMAND,
  RESTART_COMMAND_TITLE,
  RESTART_BUTTON,
  LAUNCH_ID_ENV_VAR,
  KC_EXECUTABLE,
  WORK_ROOT_ENV_VAR,
  OPEN_SESSION_PANEL_COMMAND,
  OPEN_SESSION_PANEL_COMMAND_TITLE,
} from '../lib/commands';

// What the manifest assertions read. A contributed entry is the other side of a two-sided
// contract with the ids and titles above, and this names the members those assertions
// compare — the button's presentation pair and its menu entry's group among them.
interface ContributedCommand {
  command: string;
  title: string;
  shortTitle?: string;
  icon?: string;
}

interface ContributedMenuEntry {
  command: string;
  when?: string;
  group?: string;
}

interface ExtensionManifest {
  contributes: {
    commands: ContributedCommand[];
    menus?: {
      commandPalette?: ContributedMenuEntry[];
      'view/title'?: ContributedMenuEntry[];
    };
  };
}

// The manifest is read from the SOURCE tree: the suite runs from the compiled mirror
// under out/, so it sits two levels up rather than one (tsconfig.json). It is required
// rather than imported because that path is resolved from the emitted file, not from
// this one.
const manifest: ExtensionManifest = require('../../package.json');

// The one place a stand-in meets the declared parameter type. `launchIdOfTerminal` takes
// the host's Terminal, and the read-back pins below hand it a partial one, one that is
// not a terminal at all and one whose injected value is not a string — which is exactly
// what they assert: everything that is not one of this command's panels answers ''.
// Widening the module's own signature would drop what they prove.
function asTerminal(stub: unknown): Terminal {
  return stub as Terminal;
}

// The argv is asserted VERBATIM, not by membership: the flag set is the whole behaviour
// of the entry — `--ui` (the picker), `--attach` (the panel becomes the session rather
// than a signal opening a second one) and `--omit-current-folder` (the work root the
// panel stands in is not offered as a launch folder).
test('runs the ruled session argv, verbatim', () => {
  assert.deepStrictEqual(startSessionCommand({}, 'launch-1'), {
    cwd: '/work',
    shellPath: 'kc',
    shellArgs: ['session', '--ui', '--attach', '--omit-current-folder'],
    launchId: 'launch-1',
  });
  assert.deepStrictEqual(startSessionCommand({}, 'launch-1').shellArgs, [
    ...START_SESSION_ARGS,
  ]);
  // The launch id is carried, never argv: `kc` reads it out of the environment the
  // panel injects, so the flag set is the same one an operator types by hand.
  assert.strictEqual(START_SESSION_ARGS.some((arg) => arg.includes('launch')), false);
});

// The executable is a bare name, so PATH resolves it — the same choice lib/plan.ts makes
// for the attach. An absolute path here would hard-code the worker mount root.
test('launches kc by bare name, not by absolute path', () => {
  assert.strictEqual(KC_EXECUTABLE, 'kc');
  assert.strictEqual(startSessionCommand({}, 'launch-1').shellPath.includes('/'), false);
});

// The shared constant is frozen, so a caller mutating what it was handed cannot rewrite
// the flag set for every later invocation.
test('hands out a private copy of the session argv', () => {
  const first = startSessionCommand({}, 'launch-1');
  first.shellArgs.push('--rogue');
  assert.deepStrictEqual(startSessionCommand({}, 'launch-1').shellArgs, [...START_SESSION_ARGS]);
  assert.strictEqual(START_SESSION_ARGS.includes('--rogue'), false);
});

// The negative the R4 ruling turns on: the working directory reaches `kc` as the
// terminal's cwd, never as `--cwd`. A `--cwd` naming the work root would resolve to
// pwd and put the "Current folder (…)" row straight back on the New tab.
test('carries no --cwd flag', () => {
  assert.strictEqual(START_SESSION_ARGS.includes('--cwd'), false);
});

test('runs in the work root the pod-spec env var names', () => {
  assert.strictEqual(
    startSessionCommand({ [WORK_ROOT_ENV_VAR]: '/elsewhere' }, 'launch-1').cwd,
    '/elsewhere'
  );
});

// The default is the same one the worker applies, so a host process that inherited no
// KUBECODER_WORK_ROOT still opens the picker where the repos are.
test('falls back to /work when the env var is unset, empty or not a string', () => {
  assert.strictEqual(resolveWorkRoot({}), '/work');
  assert.strictEqual(resolveWorkRoot({ [WORK_ROOT_ENV_VAR]: '' }), '/work');
  // The not-a-string clause of this test's own name. `NodeJS.ProcessEnv` declares string
  // values, so the pin is admitted here: what it proves is that a variable a host set to
  // something else degrades to the default rather than being coerced into a work root.
  const notAString = { [WORK_ROOT_ENV_VAR]: 42 } as unknown as NodeJS.ProcessEnv;
  assert.strictEqual(resolveWorkRoot(notAString), '/work');
  assert.strictEqual(resolveWorkRoot(undefined), '/work');
  assert.strictEqual(startSessionCommand(undefined, 'launch-1').cwd, '/work');
});

// Exact shape, like buildTerminalOptions. `shellPath`/`shellArgs` are what make the
// command the panel's own process, so leaving the session closes the tab. Load-bearing
// by their absence: no `name`, so the tab renders Claude's live OSC title, and no
// `strictEnv`, which would drop the window id the extension injects window-wide.
test('produces exactly the expected launched-command options shape', () => {
  const icon = { id: 'sparkle' };
  const options = buildLaunchedCommandOptions(
    { cwd: '/work', shellPath: 'kc', shellArgs: ['x'], launchId: 'launch-1' },
    icon
  );
  assert.deepStrictEqual(options, {
    cwd: '/work',
    shellPath: 'kc',
    shellArgs: ['x'],
    iconPath: icon,
    isTransient: true,
    env: { KUBECODER_VSCODE_LAUNCH_ID: 'launch-1' },
  });
  // The icon crosses the seam by reference: it is constructed in extension.ts, the
  // only module allowed to import `vscode`.
  assert.strictEqual(options.iconPath, icon);
});

// The launch id is the ONLY thing injected into this panel: it identifies the panel,
// and the session name it eventually stands for is not knowable at create time.
test('injects the launch id and nothing else into the panel environment', () => {
  const options = buildLaunchedCommandOptions(
    { cwd: '/work', shellPath: 'kc', shellArgs: [], launchId: 'launch-1' },
    { id: 'sparkle' }
  );
  assert.ok(options.env, 'the launched options carry no environment block');
  assert.deepStrictEqual(Object.keys(options.env), [LAUNCH_ID_ENV_VAR]);
  // Its own env block, not the window-wide EnvironmentVariableCollection: a frame
  // carrying this id is trusted as THIS panel's, so no other process may inherit it.
  assert.strictEqual(LAUNCH_ID_ENV_VAR, 'KUBECODER_VSCODE_LAUNCH_ID');
});

// The read-back the double-open guard rests on: a panel this command opened answers
// its id, and every other terminal answers '' — the same uniform "not one of ours" the
// session-name read-back gives, so a foreign shell can never be treated as a panel.
test('reads the launch id back off a panel this command opened', () => {
  const options = buildLaunchedCommandOptions(
    { cwd: '/work', shellPath: 'kc', shellArgs: [], launchId: 'launch-1' },
    { id: 'sparkle' }
  );
  assert.strictEqual(launchIdOfTerminal(asTerminal({ creationOptions: options })), 'launch-1');

  assert.strictEqual(launchIdOfTerminal(asTerminal({ creationOptions: { env: {} } })), '');
  assert.strictEqual(launchIdOfTerminal(asTerminal({ creationOptions: {} })), '');
  assert.strictEqual(launchIdOfTerminal(asTerminal({})), '');
  assert.strictEqual(launchIdOfTerminal(undefined), '');
  // A restore panel carries the session identity instead, and is not a launched one.
  assert.strictEqual(
    launchIdOfTerminal(
      asTerminal({ creationOptions: { env: { KUBECODER_VSCODE_SESSION_NAME: 'claude' } } })
    ),
    ''
  );
  // A non-string value degrades to absent rather than being coerced into an id.
  assert.strictEqual(
    launchIdOfTerminal(asTerminal({ creationOptions: { env: { [LAUNCH_ID_ENV_VAR]: 42 } } })),
    ''
  );
});

// Exact shape, because every member is the operator's ruling: the terminal is the verb's
// own and reused by it (`dedicated`), always revealed, focused because the operator asked
// for the verb, and unbannered so nothing sits over a finished build's output.
test('produces exactly the ruled task presentation shape', () => {
  // Both kinds are `vscode` enum members — numbers the host defines — and this seam
  // passes them through by reference, reading nothing off either. An opaque sentinel is
  // what makes that assertable, so it is admitted here rather than replaced by a number
  // the identity assertions below could not tell from any other.
  const panelKind = { id: 'dedicated' } as unknown as TaskPanelKind;
  const revealKind = { id: 'always' } as unknown as TaskRevealKind;
  assert.deepStrictEqual(buildProjectTaskPresentation(panelKind, revealKind), {
    panel: panelKind,
    reveal: revealKind,
    focus: true,
    showReuseMessage: false,
  });
  // Both kinds cross the seam by reference: they are `vscode` enum members, constructed
  // in extension.ts, the only module allowed to import `vscode`.
  const built = buildProjectTaskPresentation(panelKind, revealKind);
  assert.strictEqual(built.panel, panelKind);
  assert.strictEqual(built.reveal, revealKind);
});

// The split is the operator's ruling, and each half is asserted as itself: the session
// entry launches (leaving it must close the tab), every project verb is a task descriptor
// (its output must survive the command). Drifting either way is a behaviour change.
test('the session entry launches; every project verb is a task', () => {
  const session = startSessionCommand({}, 'launch-1');
  assert.strictEqual(typeof session.shellPath, 'string');
  assert.ok(Array.isArray(session.shellArgs));
  assert.strictEqual('command' in session, false);

  for (const spec of PROJECT_COMMANDS) {
    const built = projectTask(spec.verb, '/work/Repo');
    assert.strictEqual(typeof built.command, 'string', spec.verb);
    assert.strictEqual('shellPath' in built, false, spec.verb);
    assert.strictEqual('shellArgs' in built, false, spec.verb);
  }
});

// `panel: dedicated` keys terminal reuse on the label, so two verbs sharing one would
// have a `test` run land in the `build` verb's terminal and overwrite its output.
test('labels every verb distinctly', () => {
  const labels = PROJECT_COMMANDS.map((spec) => projectTask(spec.verb, '/work/Repo').label);
  assert.strictEqual(new Set(labels).size, labels.length);
});

// Display only — it never reaches a shell, which is why it may be a plain join.
test('describes a launched command as its executable and argv', () => {
  assert.strictEqual(
    describeCommand(startSessionCommand({}, 'launch-1')),
    'kc session --ui --attach --omit-current-folder'
  );
});

// The command id is a two-sided contract: registerCommand uses the constant and the
// palette entry comes from package.json. A drift between them is a palette entry that
// fires nothing, which no other test here could catch.
test('contributes the registered command id to the palette', () => {
  const entry = manifest.contributes.commands.find(
    (command) => command.command === START_SESSION_COMMAND
  );
  assert.ok(entry, 'package.json contributes no ' + START_SESSION_COMMAND + ' command');
  assert.strictEqual(entry.title, 'KubeCoder: Start Claude Session');
});

// The command's second entry point (slice 196, R1): a title action in the terminal
// panel's own view title menu, over the same registered id. `view/title` gated
// `view == terminal` is the pair VS Code's contributes.menus reference gives as its
// example of contributing into the terminal, and the pair ms-python.vscode-python-envs
// ships its terminal activate button on. The array is compared whole, so a second entry
// under this menu has to be added deliberately.
test('contributes the session command to the terminal panel title menu', () => {
  assert.deepStrictEqual((manifest.contributes.menus || {})['view/title'], [
    {
      command: START_SESSION_COMMAND,
      when: 'view == terminal',
      group: 'navigation@0',
    },
  ]);
});

// The one presentation member behind the button. `icon` is what VS Code shows for a
// title-menu item represented as a button, and it is the sparkle the command's own panel
// already carries (extension.ts). There is deliberately no `shortTitle`: the terminal
// panel's toolbar does not render one, so the button hovers as the full `title` either way
// and a short title would name a label that never appears.
test('presents the session command as a sparkle button under its full title', () => {
  const entry = manifest.contributes.commands.find(
    (command) => command.command === START_SESSION_COMMAND
  );
  assert.ok(entry, 'package.json contributes no ' + START_SESSION_COMMAND + ' command');
  assert.strictEqual(entry.icon, '$(sparkle)');
  assert.strictEqual(entry.shortTitle, undefined);
  assert.strictEqual(entry.title, 'KubeCoder: Start Claude Session');
});

// All six `kc project` verbs, and only those six — a seventh entry here would be a palette
// command for a subcommand `kc project` does not have.
test('covers exactly the six kc project verbs', () => {
  assert.deepStrictEqual(
    PROJECT_COMMANDS.map((spec) => spec.verb),
    ['setup', 'build', 'test', 'lint', 'list', 'info']
  );
});

// The guard set is the verbs' own behaviour, not a policy choice: five exit 1 on an absent
// manifest, and `info` is the one that reports that state itself and exits 0.
test('guards every verb except info', () => {
  for (const spec of PROJECT_COMMANDS) {
    assert.strictEqual(spec.guarded, spec.verb !== 'info', spec.verb);
  }
});

// The bare verb, verbatim, in the ruled task shape: the working directory is the task's,
// so there is no `--project` selection to make and no path on the line. `kc project`
// resolves its manifest relative to its own cwd with no upward tree-walk, so the cwd IS
// the selection.
test('runs the bare verb in the repo it is handed', () => {
  assert.deepStrictEqual(projectTask('build', '/work/KubeCoder'), {
    label: 'kc project build',
    type: 'shell',
    source: 'KubeCoder',
    command: 'kc project build',
    cwd: '/work/KubeCoder',
  });
  for (const spec of PROJECT_COMMANDS) {
    const built = projectTask(spec.verb, '/work/Repo');
    assert.strictEqual(built.command, 'kc project ' + spec.verb);
    assert.strictEqual(built.command.includes('--project'), false);
  }
});

// The same two-sided contract as the session entry, once per verb: registerCommand uses
// the id from this table and the palette entry comes from package.json.
test('contributes every project command id and title to the palette', () => {
  for (const spec of PROJECT_COMMANDS) {
    const entry = manifest.contributes.commands.find((command) => command.command === spec.id);
    assert.ok(entry, 'package.json contributes no ' + spec.id + ' command');
    assert.strictEqual(entry.title, spec.title);
  }
  // The operator's own example wording for the surface.
  const build = PROJECT_COMMANDS.find((spec) => spec.verb === 'build');
  assert.ok(build, 'the table has no build verb');
  assert.strictEqual(build.title, 'KubeCoder: Build Project');
});

// Every contributed entry reads as KubeCoder's under the one prefix the operator types
// at F1 — the cross-extension entry below included, which is hidden from the palette but
// still carries it — and nothing here is a task: a `contributes.taskDefinitions` block
// would mean the surface had drifted onto "Tasks: Run Task", which the R5 ruling excludes.
test('contributes commands only, never tasks', () => {
  for (const command of manifest.contributes.commands) {
    assert.ok(
      command.title.startsWith('KubeCoder: '),
      command.command + ' is titled ' + command.title
    );
  }
  assert.strictEqual('taskDefinitions' in manifest.contributes, false);
});

// ---------------------------------------------------------------------------
// The Stop entry (slice 152, R4/R5). One of the palette's two lifecycle verbs, and the
// only one that ends the pod for good — so the modal is where the confirmation lives,
// and `kc env stop` deliberately has none. The Restart entry below is its twin.
// ---------------------------------------------------------------------------

const STOP_DETAIL =
  "Stopping shuts the environment's pod down: this window loses its connection and " +
  'the sessions running in the pod end. The environment stays stopped until it is ' +
  'started again.\n\n' +
  'Cancel makes no change.';

test('the stop dialog names the environment and offers one button', () => {
  assert.deepStrictEqual(buildStopDialog({ name: 'backend', envId: 'backend-a1b2c3' }), {
    message: 'Stop environment "backend"?',
    detail: STOP_DETAIL,
    buttons: ['Stop'],
  });
});

// The name file is the live source and it is unset until something writes it, so the
// pod's own env id is what the dialog says then — the same fallback the restart dialog's
// lead line takes.
test('the stop dialog falls back to the env id when no display name is set', () => {
  for (const name of ['', undefined, null]) {
    assert.strictEqual(
      buildStopDialog({ name, envId: 'backend-a1b2c3' }).message,
      'Stop environment "backend-a1b2c3"?'
    );
  }
});

// The ruled confirmation (R5): the modal's own Cancel and an Escape both resolve to
// something that is not the button, and neither may stop anything.
test('only the Stop button stops', () => {
  assert.strictEqual(stopConfirmed('Stop'), true);
  assert.strictEqual(stopConfirmed(undefined), false);
  assert.strictEqual(stopConfirmed('Cancel'), false);
  assert.strictEqual(stopConfirmed('stop'), false);
});

// The same two-sided contract as every other palette entry: registerCommand uses the
// constant and the entry comes from package.json.
test('contributes the stop command id and title to the palette', () => {
  const entry = manifest.contributes.commands.find((command) => command.command === STOP_COMMAND);
  assert.ok(entry, 'package.json contributes no ' + STOP_COMMAND + ' command');
  assert.strictEqual(entry.title, STOP_COMMAND_TITLE);
  assert.strictEqual(STOP_COMMAND_TITLE, 'KubeCoder: Stop Environment');
});

// The Restart entry (slice 174, R1). Its dialog is Stop's twin: it names the environment
// the same way and says what pressing the button costs — this window's connection and the
// sessions running in the pod.
const RESTART_DETAIL =
  "Restarting re-reads the environment's configuration and recreates its pod: this " +
  'window loses its connection and the sessions running in the pod end. An invalid ' +
  'configuration is refused with its error and the environment keeps running.\n\n' +
  'Cancel makes no change.';

test('the restart dialog names the environment and offers one button', () => {
  assert.deepStrictEqual(buildRestartCommandDialog({ name: 'backend', envId: 'backend-a1b2c3' }), {
    message: 'Restart environment "backend"?',
    detail: RESTART_DETAIL,
    buttons: ['Restart'],
  });
});

test('the restart dialog falls back to the env id when no display name is set', () => {
  for (const name of ['', undefined, null]) {
    assert.strictEqual(
      buildRestartCommandDialog({ name, envId: 'backend-a1b2c3' }).message,
      'Restart environment "backend-a1b2c3"?'
    );
  }
});

// Only the confirming button acts: the modal's own Cancel and an Escape both resolve to
// something that is not the button, and neither restarts anything.
test('only the Restart button restarts', () => {
  assert.strictEqual(restartCommandConfirmed(RESTART_BUTTON), true);
  assert.strictEqual(restartCommandConfirmed('Restart'), true);
  assert.strictEqual(restartCommandConfirmed(undefined), false);
  assert.strictEqual(restartCommandConfirmed('Cancel'), false);
  assert.strictEqual(restartCommandConfirmed('restart'), false);
});

// The same two-sided contract as every other palette entry, on the title the operator
// asked for verbatim: a drift between the manifest and the constant is an F1 entry that
// fires nothing.
test('contributes the restart command id and title to the palette', () => {
  const entry = manifest.contributes.commands.find(
    (command) => command.command === RESTART_COMMAND
  );
  assert.ok(entry, 'package.json contributes no ' + RESTART_COMMAND + ' command');
  assert.strictEqual(entry.title, RESTART_COMMAND_TITLE);
  assert.strictEqual(RESTART_COMMAND_TITLE, 'KubeCoder: Restart Environment');
});

// The palette's two lifecycle entries are distinct commands with distinct ids, and
// neither is the warning surface's internal one.
test('the restart entry is its own command, not the stop one', () => {
  assert.notStrictEqual(RESTART_COMMAND, STOP_COMMAND);
  assert.strictEqual(RESTART_COMMAND, 'kubecoder.restartEnvironment');
});

// ---------------------------------------------------------------------------
// The cross-extension attach entry (slice 181, R27). The desktop extension invokes this
// id and VS Code routes it across the window's two extension hosts, so the id is a
// contract with a SECOND project — vscode-desktop/test/manifest.test.ts asserts the other
// half against this same manifest.
// ---------------------------------------------------------------------------

test('contributes the cross-extension attach id and title', () => {
  const entry = manifest.contributes.commands.find(
    (command) => command.command === OPEN_SESSION_PANEL_COMMAND
  );
  assert.ok(entry, 'package.json contributes no ' + OPEN_SESSION_PANEL_COMMAND + ' command');
  assert.strictEqual(entry.title, OPEN_SESSION_PANEL_COMMAND_TITLE);
});

// It acts on the session its caller names, and F1 hands a command no argument at all — so a
// palette entry for it could only ever fire on nothing. `when: false` is how the manifest
// says a contributed command is reachable from its caller alone.
test('hides the cross-extension attach entry from the palette', () => {
  const palette = (manifest.contributes.menus || {}).commandPalette || [];
  assert.deepStrictEqual(palette, [{ command: OPEN_SESSION_PANEL_COMMAND, when: 'false' }]);
});

// Every other entry IS a palette entry: hiding one is what this manifest does for the one
// command that takes an argument, and nothing else may quietly join it.
test('hides nothing but the cross-extension attach entry', () => {
  const hidden = ((manifest.contributes.menus || {}).commandPalette || [])
    .filter((entry) => entry.when === 'false')
    .map((entry) => entry.command);
  assert.deepStrictEqual(hidden, [OPEN_SESSION_PANEL_COMMAND]);
});

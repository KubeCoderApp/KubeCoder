'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const {
  startSessionCommand,
  projectTask,
  buildLaunchedCommandOptions,
  buildProjectTaskPresentation,
  describeCommand,
  resolveWorkRoot,
  PROJECT_COMMANDS,
  PROJECT_TASK_TYPE,
  PROJECT_TASK_SOURCE,
  START_SESSION_COMMAND,
  START_SESSION_ARGS,
  KC_EXECUTABLE,
  WORK_ROOT_ENV_VAR,
} = require('../lib/commands');

const manifest = require('../package.json');

// The argv is asserted VERBATIM, not by membership: the flag set is the whole behaviour
// of the entry — `--ui` (the picker), `--attach` (the panel becomes the session rather
// than a signal opening a second one) and `--omit-current-folder` (the work root the
// panel stands in is not offered as a launch folder).
test('runs the ruled session argv, verbatim', () => {
  assert.deepStrictEqual(startSessionCommand({}), {
    cwd: '/work',
    shellPath: 'kc',
    shellArgs: ['session', '--ui', '--attach', '--omit-current-folder'],
  });
  assert.deepStrictEqual(startSessionCommand({}).shellArgs, [...START_SESSION_ARGS]);
});

// The executable is a bare name, so PATH resolves it — the same choice lib/plan.js makes
// for the attach. An absolute path here would hard-code the worker mount root.
test('launches kc by bare name, not by absolute path', () => {
  assert.strictEqual(KC_EXECUTABLE, 'kc');
  assert.strictEqual(startSessionCommand({}).shellPath.includes('/'), false);
});

// The shared constant is frozen, so a caller mutating what it was handed cannot rewrite
// the flag set for every later invocation.
test('hands out a private copy of the session argv', () => {
  const first = startSessionCommand({});
  first.shellArgs.push('--rogue');
  assert.deepStrictEqual(startSessionCommand({}).shellArgs, [...START_SESSION_ARGS]);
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
    startSessionCommand({ [WORK_ROOT_ENV_VAR]: '/elsewhere' }).cwd,
    '/elsewhere'
  );
});

// The default is the same one the worker applies, so a host process that inherited no
// KUBECODER_WORK_ROOT still opens the picker where the repos are.
test('falls back to /work when the env var is unset, empty or not a string', () => {
  assert.strictEqual(resolveWorkRoot({}), '/work');
  assert.strictEqual(resolveWorkRoot({ [WORK_ROOT_ENV_VAR]: '' }), '/work');
  assert.strictEqual(resolveWorkRoot({ [WORK_ROOT_ENV_VAR]: 42 }), '/work');
  assert.strictEqual(resolveWorkRoot(undefined), '/work');
  assert.strictEqual(startSessionCommand(undefined).cwd, '/work');
});

// Exact shape, like buildTerminalOptions. `shellPath`/`shellArgs` are what make the
// command the panel's own process, so leaving the session closes the tab. Load-bearing
// by their absence: no `name`, so the tab renders Claude's live OSC title, and no `env`,
// so nothing here can be mistaken for a session panel's identity.
test('produces exactly the expected launched-command options shape', () => {
  const icon = { id: 'sparkle' };
  const options = buildLaunchedCommandOptions(
    { cwd: '/work', shellPath: 'kc', shellArgs: ['x'] },
    icon
  );
  assert.deepStrictEqual(options, {
    cwd: '/work',
    shellPath: 'kc',
    shellArgs: ['x'],
    iconPath: icon,
    isTransient: true,
  });
  // The icon crosses the seam by reference: it is constructed in extension.js, the
  // only module allowed to import `vscode`.
  assert.strictEqual(options.iconPath, icon);
});

// Exact shape, because every member is the operator's ruling: the terminal is the verb's
// own and reused by it (`dedicated`), always revealed, focused because the operator asked
// for the verb, and unbannered so nothing sits over a finished build's output.
test('produces exactly the ruled task presentation shape', () => {
  const panelKind = { id: 'dedicated' };
  const revealKind = { id: 'always' };
  assert.deepStrictEqual(buildProjectTaskPresentation(panelKind, revealKind), {
    panel: panelKind,
    reveal: revealKind,
    focus: true,
    showReuseMessage: false,
  });
  // Both kinds cross the seam by reference: they are `vscode` enum members, constructed
  // in extension.js, the only module allowed to import `vscode`.
  const built = buildProjectTaskPresentation(panelKind, revealKind);
  assert.strictEqual(built.panel, panelKind);
  assert.strictEqual(built.reveal, revealKind);
});

// The split is the operator's ruling, and each half is asserted as itself: the session
// entry launches (leaving it must close the tab), every project verb is a task descriptor
// (its output must survive the command). Drifting either way is a behaviour change.
test('the session entry launches; every project verb is a task', () => {
  const session = startSessionCommand({});
  assert.strictEqual(typeof session.shellPath, 'string');
  assert.ok(Array.isArray(session.shellArgs));
  assert.strictEqual('command' in session, false);

  for (const spec of PROJECT_COMMANDS) {
    const built = projectTask(spec.verb, '/work/Repo');
    assert.strictEqual(built.type, PROJECT_TASK_TYPE, spec.verb);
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
    describeCommand(startSessionCommand({})),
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
    source: PROJECT_TASK_SOURCE,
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
  assert.strictEqual(
    PROJECT_COMMANDS.find((spec) => spec.verb === 'build').title,
    'KubeCoder: Build Project'
  );
});

// Every contributed entry is a palette entry under the one prefix the operator types
// at F1, and nothing here is a task: a `contributes.taskDefinitions` block would mean
// the surface had drifted onto "Tasks: Run Task", which the R5 ruling excludes.
test('contributes commands only, never tasks', () => {
  for (const command of manifest.contributes.commands) {
    assert.ok(
      command.title.startsWith('KubeCoder: '),
      command.command + ' is titled ' + command.title
    );
  }
  assert.strictEqual('taskDefinitions' in manifest.contributes, false);
});

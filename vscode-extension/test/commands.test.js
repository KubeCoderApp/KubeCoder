'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const {
  startSessionCommand,
  projectCommand,
  buildCommandTerminalOptions,
  resolveWorkRoot,
  PROJECT_COMMANDS,
  START_SESSION_COMMAND,
  START_SESSION_COMMAND_LINE,
  WORK_ROOT_ENV_VAR,
} = require('../lib/commands');

const manifest = require('../package.json');

// The command line is asserted VERBATIM, not by substring: the flag set is the whole
// behaviour of the entry — `--ui` (the picker), `--attach` (the panel becomes the
// session rather than a signal opening a second one) and `--omit-current-folder` (the
// work root the panel stands in is not offered as a launch folder).
test('runs the ruled session command line, verbatim', () => {
  assert.strictEqual(
    startSessionCommand({}).commandLine,
    'kc session --ui --attach --omit-current-folder'
  );
  assert.strictEqual(startSessionCommand({}).commandLine, START_SESSION_COMMAND_LINE);
});

// The negative the R4 ruling turns on: the working directory reaches `kc` as the
// terminal's cwd, never as `--cwd`. A `--cwd` naming the work root would resolve to
// pwd and put the "Current folder (…)" row straight back on the New tab.
test('carries no --cwd flag', () => {
  assert.strictEqual(START_SESSION_COMMAND_LINE.includes('--cwd'), false);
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

// Exact shape, like buildTerminalOptions: two members are load-bearing by their
// absence. No `shellPath`/`shellArgs` — the line is sent into a shell so the panel
// outlives the command — and no `name`, so the tab renders Claude's live OSC title.
test('produces exactly the expected command-terminal options shape', () => {
  const icon = { id: 'sparkle' };
  const options = buildCommandTerminalOptions({ cwd: '/work', commandLine: 'kc x' }, icon);
  assert.deepStrictEqual(options, {
    cwd: '/work',
    iconPath: icon,
    isTransient: true,
  });
  // The icon crosses the seam by reference: it is constructed in extension.js, the
  // only module allowed to import `vscode`.
  assert.strictEqual(options.iconPath, icon);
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

// The bare verb, verbatim: the working directory is the terminal's, so there is no
// `--project` selection to make and no path on the line. `kc project` resolves its
// manifest relative to its own cwd with no upward tree-walk, so the cwd IS the selection.
test('runs the bare verb in the repo it is handed', () => {
  assert.deepStrictEqual(projectCommand('build', '/work/KubeCoder'), {
    cwd: '/work/KubeCoder',
    commandLine: 'kc project build',
  });
  for (const spec of PROJECT_COMMANDS) {
    const built = projectCommand(spec.verb, '/work/Repo');
    assert.strictEqual(built.commandLine, 'kc project ' + spec.verb);
    assert.strictEqual(built.commandLine.includes('--project'), false);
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

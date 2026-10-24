import { test } from 'node:test';
import * as assert from 'node:assert';
import type { EnvStatus, Environment } from '../contracts/contracts';
import {
  DEFAULT_LIST_TITLE,
  HIDDEN_LIST_TITLE,
  MANAGED_MARK,
  STOPPED_MARK,
  cleanlyManaged,
  cleanlyStopped,
  environmentList,
  managingClient,
  startLeavesHiddenList,
} from '../lib/env-list';
import type { EnvironmentListInput } from '../lib/env-list';

// An environment as the lists read one: its id, status, mode, issues and manager. Nothing else is
// read, so the fixture states those and casts.
function environment(envId: string, overrides: Partial<Environment> = {}): Environment {
  return {
    envId,
    status: 'running',
    mode: 'normal',
    issues: [],
    managedBy: null,
    ...overrides,
  } as Environment;
}

const WARNING = { severity: 'warning', title: 'dead weight' } as const;

function list(
  fleet: Environment[],
  overrides: Partial<EnvironmentListInput> = {}
): ReturnType<typeof environmentList> {
  return environmentList({
    fleet,
    loaded: true,
    hiddenShown: false,
    attached: () => false,
    ...overrides,
  });
}

function ids(envs: Environment[]): string[] {
  return envs.map((env) => env.envId);
}

const STATUSES: EnvStatus[] = [
  'provisioning',
  'running',
  'stopping',
  'stopped',
  'starting',
  'deleting',
  'error',
];

// --- the predicates -----------------------------------------------------------------------

test('the manager is the client name, and null, absent or empty is nobody', () => {
  assert.strictEqual(managingClient(environment('env-a', { managedBy: 'pilot' })), 'pilot');
  assert.strictEqual(managingClient(environment('env-a')), undefined);
  assert.strictEqual(managingClient(environment('env-a', { managedBy: '' })), undefined);
  const predating = environment('env-a') as Partial<Environment>;
  delete predating.managedBy;
  assert.strictEqual(managingClient(predating as Environment), undefined);
});

// The bot's predicate: stopped, normal mode, no issue of either severity.
test('cleanly stopped is stopped, in normal mode, with no issue', () => {
  assert.deepStrictEqual(
    STATUSES.filter((status) => cleanlyStopped(environment('env-a', { status }))),
    ['stopped']
  );
  assert.ok(!cleanlyStopped(environment('env-a', { status: 'stopped', mode: 'recovery' })));
  assert.ok(!cleanlyStopped(environment('env-a', { status: 'stopped', issues: [WARNING] })));
  assert.ok(
    !cleanlyStopped(
      environment('env-a', { status: 'stopped', issues: [{ severity: 'error', title: 'x' }] })
    )
  );
  // An issues channel the snapshot omits is no issue.
  assert.ok(cleanlyStopped(environment('env-a', { status: 'stopped', issues: undefined })));
});

test('cleanly managed is managed, in any status but error, in normal mode, with no issue', () => {
  const managed = { managedBy: 'pilot' };
  assert.deepStrictEqual(
    STATUSES.filter((status) => cleanlyManaged(environment('env-a', { status, ...managed }))),
    ['provisioning', 'running', 'stopping', 'stopped', 'starting', 'deleting']
  );
  assert.ok(!cleanlyManaged(environment('env-a', { mode: 'recovery', ...managed })));
  assert.ok(!cleanlyManaged(environment('env-a', { issues: [WARNING], ...managed })));
  assert.ok(!cleanlyManaged(environment('env-a')));
});

// --- the default list ---------------------------------------------------------------------

test('the default list hides the cleanly stopped and the cleanly managed, and nothing else', () => {
  const fleet = [
    environment('running'),
    environment('stopped', { status: 'stopped' }),
    environment('stopped-recovery', { status: 'stopped', mode: 'recovery' }),
    environment('stopped-warned', { status: 'stopped', issues: [WARNING] }),
    environment('errored', { status: 'error' }),
    environment('managed', { managedBy: 'pilot' }),
    environment('managed-stopped', { status: 'stopped', managedBy: 'pilot' }),
    environment('managed-error', { status: 'error', managedBy: 'pilot' }),
    environment('managed-warned', { issues: [WARNING], managedBy: 'pilot' }),
    environment('managed-recovery', { mode: 'recovery', managedBy: 'pilot' }),
  ];

  const shown = list(fleet);
  assert.deepStrictEqual(ids(shown.rows), [
    'running',
    'stopped-recovery',
    'stopped-warned',
    'errored',
    'managed-error',
    'managed-warned',
    'managed-recovery',
  ]);

  const hidden = list(fleet, { hiddenShown: true });
  assert.deepStrictEqual(ids(hidden.rows), ['stopped', 'managed', 'managed-stopped']);
});

test('the title says which list the view shows', () => {
  const fleet = [environment('a'), environment('b', { status: 'stopped' })];
  assert.strictEqual(list(fleet).title, DEFAULT_LIST_TITLE);
  assert.strictEqual(list(fleet, { hiddenShown: true }).title, HIDDEN_LIST_TITLE);
  assert.strictEqual(HIDDEN_LIST_TITLE, 'Environments - hidden');
  // An empty or unread list is still the list it is.
  assert.strictEqual(list([], { hiddenShown: true }).title, HIDDEN_LIST_TITLE);
  assert.strictEqual(list([], { loaded: false, hiddenShown: true }).title, HIDDEN_LIST_TITLE);
  assert.strictEqual(list([], { loaded: false }).title, DEFAULT_LIST_TITLE);
});

// A stopped managed environment is counted once, under managed, and a kind with none hidden is
// left out.
test('the default list description counts what it hides, by kind', () => {
  const fleet = [
    environment('a', { status: 'stopped' }),
    environment('b', { status: 'stopped' }),
    environment('c', { managedBy: 'pilot' }),
    environment('d', { status: 'stopped', managedBy: 'pilot' }),
    environment('e', { status: 'stopped', managedBy: 'mcp' }),
    environment('f'),
  ];
  assert.strictEqual(list(fleet).description, '2◻ 3☍');
  assert.strictEqual(list([...fleet.slice(0, 2), fleet[5]]).description, '2◻');
  assert.strictEqual(list(fleet.slice(2, 3).concat(fleet[5])).description, '1☍');
  assert.strictEqual(STOPPED_MARK, '\u25fb');
  assert.strictEqual(MANAGED_MARK, '\u260d');
});

test('a default list that hides nothing carries no description', () => {
  assert.strictEqual(list([environment('a')]).description, undefined);
  assert.strictEqual(list([]).description, undefined);
});

// The count is no message line, so it does not stand between the empty default list and its
// welcome contents.
test('an empty default list still counts what it hides', () => {
  const emptied = list([
    environment('a', { status: 'stopped' }),
    environment('b', { managedBy: 'pilot' }),
  ]);
  assert.deepStrictEqual(emptied.rows, []);
  assert.strictEqual(emptied.description, '1◻ 1☍');
});

// The attached environment is in the default list whatever its state, so it is neither in the
// hidden list nor counted.
test('the attached environment is always in the default list', () => {
  const fleet = [
    environment('stopped', { status: 'stopped' }),
    environment('managed', { managedBy: 'pilot' }),
    environment('other', { status: 'stopped' }),
  ];
  const attached = (envId: string): boolean => envId === 'stopped' || envId === 'managed';

  const shown = list(fleet, { attached });
  assert.deepStrictEqual(ids(shown.rows), ['stopped', 'managed']);
  assert.strictEqual(shown.description, '1◻');
  assert.deepStrictEqual(ids(list(fleet, { attached, hiddenShown: true }).rows), ['other']);
});

// --- the hidden list ----------------------------------------------------------------------

// The count rides beside the eye, which the hidden list's header swaps for Back.
test('the hidden list keeps the fleet order and carries no description', () => {
  const fleet = [
    environment('b', { managedBy: 'pilot' }),
    environment('a', { status: 'stopped' }),
    environment('c', { status: 'stopped', managedBy: 'pilot' }),
  ];
  const hidden = list(fleet, { hiddenShown: true });
  assert.deepStrictEqual(ids(hidden.rows), ['b', 'a', 'c']);
  assert.strictEqual(hidden.description, undefined);
});

// A start moves an environment off `stopped`, which takes one of the operator's own out of the
// hidden list; a managed one stays hidden in any status but `error`.
test('a start takes an environment of the operator own out of the hidden list', () => {
  assert.ok(startLeavesHiddenList(environment('a', { status: 'stopped' })));
  assert.ok(!startLeavesHiddenList(environment('b', { status: 'stopped', managedBy: 'pilot' })));
});

// --- what the welcome contents read -------------------------------------------------------

test('the welcome state is unloaded until a fleet is read, then whether anything is hidden', () => {
  assert.strictEqual(list([], { loaded: false }).hiddenEnvironments, 'unloaded');
  assert.strictEqual(list([]).hiddenEnvironments, 'none');
  assert.strictEqual(list([environment('a')]).hiddenEnvironments, 'none');
  assert.strictEqual(
    list([environment('a', { status: 'stopped' })]).hiddenEnvironments,
    'some'
  );
  // The same in the hidden list: the key reads what the default list hides.
  assert.strictEqual(
    list([environment('a', { status: 'stopped' })], { hiddenShown: true }).hiddenEnvironments,
    'some'
  );
  // An attached environment is shown, so it hides nothing.
  assert.strictEqual(
    list([environment('a', { status: 'stopped' })], { attached: () => true }).hiddenEnvironments,
    'none'
  );
});

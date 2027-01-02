import { test } from 'node:test';
import * as assert from 'node:assert';
import type { EnvStatus, Environment } from '../contracts/contracts';
import type { OpenActions } from '../lib/env-actions';
import { environmentGroup, environmentPicks, rowVerbs } from '../lib/env-pick';
import {
  CREATE_SESSION_COMMAND_ID,
  DELETE_ENVIRONMENT_COMMAND_ID,
  KILL_ENVIRONMENT_COMMAND_ID,
  OPEN_ENVIRONMENT_FILES_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
  RENAME_ENVIRONMENT_COMMAND_ID,
  RESET_ENVIRONMENT_COMMAND_ID,
  RESTART_ENVIRONMENT_COMMAND_ID,
  RETRY_ENVIRONMENT_COMMAND_ID,
  START_ENVIRONMENT_COMMAND_ID,
  STOP_ENVIRONMENT_COMMAND_ID,
} from '../lib/views';

const OPEN_ON: OpenActions = { ssh: true, tunnel: true };

// An environment as the pick reads one. The verbs read its capabilities and endpoints too, so
// every field the row tokens read is stated; the rest is cast away.
function environment(envId: string, overrides: Partial<Environment> = {}): Environment {
  return {
    envId,
    name: null,
    status: 'running',
    mode: 'normal',
    issues: [],
    managedBy: null,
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
    ...overrides,
  } as Environment;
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

// What the first step shows, one string per entry: a separator as `-- <group>`, an environment as
// `<label> (<description>)`.
function shown(fleet: Environment[]): string[] {
  return environmentPicks(fleet).map((pick) =>
    pick.kind === 'separator' ? '-- ' + pick.label : pick.label + ' (' + pick.description + ')'
  );
}

// --- the groups ---------------------------------------------------------------------------

test('a managed environment is in the managed group whatever its status', () => {
  for (const status of STATUSES) {
    const managed = environment('env-a', { status, managedBy: 'pilot' });
    assert.strictEqual(environmentGroup(managed), 'managed', status);
  }
  // Trouble does not move it: the group says who tends it, not whether it needs the operator.
  assert.strictEqual(
    environmentGroup(
      environment('env-a', {
        status: 'stopped',
        managedBy: 'pilot',
        issues: [{ severity: 'error', title: 'broken' }],
      } as Partial<Environment>)
    ),
    'managed'
  );
});

test('an environment of the operator own is stopped when stopped, and running otherwise', () => {
  assert.deepStrictEqual(
    STATUSES.map((status) => environmentGroup(environment('env-a', { status }))),
    ['running', 'running', 'running', 'stopped', 'running', 'running', 'running']
  );
  // An empty manager is nobody, as it is in the view.
  assert.strictEqual(
    environmentGroup(environment('env-a', { status: 'stopped', managedBy: '' })),
    'stopped'
  );
});

// --- the first step -----------------------------------------------------------------------

test('the fleet lists under running, stopped and managed, each item showing its status', () => {
  assert.deepStrictEqual(
    shown([
      environment('env-m', { name: 'pilot-2', status: 'stopped', managedBy: 'pilot' }),
      environment('env-s', { name: 'old', status: 'stopped' }),
      environment('env-e', { name: 'broken', status: 'error' }),
      environment('env-r', { name: 'alpha' }),
      environment('env-n', { name: 'pilot-1', status: 'error', managedBy: 'pilot' }),
      environment('env-p', { name: 'fresh', status: 'provisioning' }),
    ]),
    [
      '-- running',
      'alpha (running)',
      'broken (error)',
      'fresh (provisioning)',
      '-- stopped',
      'old (stopped)',
      '-- managed',
      'pilot-1 (error)',
      'pilot-2 (stopped)',
    ]
  );
});

// Ruling D1: the comparison the view's rows use, so a run of digits sorts as its number, and the
// env-id stands in for a missing name.
test('each group is in natural order, an unnamed environment under its env-id', () => {
  assert.deepStrictEqual(
    shown([
      environment('env-c', { name: 'KubeCoder-10' }),
      environment('env-b', { name: 'KubeCoder-2' }),
      environment('env-a'),
      environment('env-e', { name: 'KubeCoder-20', status: 'stopped' }),
      environment('env-d', { name: 'KubeCoder-3', status: 'stopped' }),
    ]),
    [
      '-- running',
      'env-a (running)',
      'KubeCoder-2 (running)',
      'KubeCoder-10 (running)',
      '-- stopped',
      'KubeCoder-3 (stopped)',
      'KubeCoder-20 (stopped)',
    ]
  );
});

test('a group holding no environment draws no separator', () => {
  assert.deepStrictEqual(shown([environment('env-a', { managedBy: 'pilot' })]), [
    '-- managed',
    'env-a (running)',
  ]);
  assert.deepStrictEqual(shown([]), []);
});

test('an item carries the environment it lists', () => {
  const env = environment('env-a', { name: 'alpha' });
  const [, item] = environmentPicks([env]);
  assert.ok(item.kind === 'environment');
  assert.strictEqual(item.environment, env);
});

// --- the second step ----------------------------------------------------------------------

// The row's verbs per status (vscode-desktop/docs/row-actions.md), named by the command each
// one's button or menu entry runs. test/manifest.test.ts holds them against the host's own match.
test('the verbs are the row verbs its status offers, in the row order', () => {
  const cases: Array<[EnvStatus, string[]]> = [
    [
      'running',
      [
        STOP_ENVIRONMENT_COMMAND_ID,
        CREATE_SESSION_COMMAND_ID,
        RESTART_ENVIRONMENT_COMMAND_ID,
        DELETE_ENVIRONMENT_COMMAND_ID,
        RENAME_ENVIRONMENT_COMMAND_ID,
      ],
    ],
    [
      'stopped',
      [
        START_ENVIRONMENT_COMMAND_ID,
        RESET_ENVIRONMENT_COMMAND_ID,
        DELETE_ENVIRONMENT_COMMAND_ID,
        RENAME_ENVIRONMENT_COMMAND_ID,
      ],
    ],
    [
      'error',
      [
        RETRY_ENVIRONMENT_COMMAND_ID,
        KILL_ENVIRONMENT_COMMAND_ID,
        DELETE_ENVIRONMENT_COMMAND_ID,
        RENAME_ENVIRONMENT_COMMAND_ID,
      ],
    ],
    [
      'starting',
      [KILL_ENVIRONMENT_COMMAND_ID, DELETE_ENVIRONMENT_COMMAND_ID, RENAME_ENVIRONMENT_COMMAND_ID],
    ],
    ['stopping', [KILL_ENVIRONMENT_COMMAND_ID, RENAME_ENVIRONMENT_COMMAND_ID]],
    ['deleting', [DELETE_ENVIRONMENT_COMMAND_ID]],
  ];
  for (const [status, commands] of cases) {
    assert.deepStrictEqual(
      rowVerbs(environment('env-a', { status }), OPEN_ON, false).map((verb) => verb.command),
      commands,
      status
    );
  }
});

// A pending start takes Start off the row, and so off the pick.
test('a pending start leaves Start out of the verbs', () => {
  assert.deepStrictEqual(
    rowVerbs(environment('env-a', { status: 'stopped' }), OPEN_ON, true).map(
      (verb) => verb.command
    ),
    [RESET_ENVIRONMENT_COMMAND_ID, DELETE_ENVIRONMENT_COMMAND_ID, RENAME_ENVIRONMENT_COMMAND_ID]
  );
});

test('the verbs carry the open pairs and the share the row would carry', () => {
  const composed = environment('env-a', {
    capabilities: {
      capacityExempt: { enabled: false },
      codeTunnel: { enabled: true },
      editor: { state: 'none', address: null, basePath: '/code/env-a', opens: null },
      fleetAdmin: { enabled: false },
      github: { level: 'rw' },
      samba: { enabled: true },
      sshd: { enabled: true },
    },
  } as Partial<Environment>);

  assert.deepStrictEqual(
    rowVerbs(composed, OPEN_ON, false).map((verb) => verb.label),
    [
      'Open over SSH',
      'Open over SSH in a New Window',
      'Open over the Tunnel',
      'Open over the Tunnel in a New Window',
      'Stop Environment',
      'Create Session',
      'Open Files over SMB',
      'Restart',
      'Delete',
      'Rename',
    ]
  );
  assert.deepStrictEqual(
    rowVerbs(composed, { ...OPEN_ON, attachedOver: 'ssh' }, false)
      .map((verb) => verb.command)
      .slice(0, 3),
    [
      OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
      OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
      STOP_ENVIRONMENT_COMMAND_ID,
    ]
  );
  assert.deepStrictEqual(
    rowVerbs(composed, { ssh: true, tunnel: false }, false)
      .map((verb) => verb.command)
      .slice(0, 3),
    [
      OPEN_ENVIRONMENT_SSH_COMMAND_ID,
      OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
      STOP_ENVIRONMENT_COMMAND_ID,
    ]
  );
  assert.ok(
    rowVerbs(composed, OPEN_ON, false).some((verb) => verb.command === OPEN_ENVIRONMENT_FILES_COMMAND_ID)
  );
});

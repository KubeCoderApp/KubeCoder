import { test } from 'node:test';
import * as assert from 'node:assert';
import {
  CREATE_SESSION_TOKEN,
  SSH_OPEN_NEW_TOKEN,
  SSH_OPEN_TOKEN,
  TUNNEL_OPEN_NEW_TOKEN,
  TUNNEL_OPEN_TOKEN,
  confirmation,
  contextMenuVerbs,
  environmentContextValue,
  environmentRowTokens,
  lifecycleSlot,
  openTokens,
  sambaHost,
  sambaTarget,
  shareAccess,
  SHARE_PROBE_CEILING_MS,
  SHARE_PROBE_NOTICE_MS,
} from '../lib/env-actions';
import { ENVIRONMENT_ROW_CONTEXT } from '../lib/views';
import type { ConfirmedVerb, OpenActions } from '../lib/env-actions';
import type { EnvStatus, Environment } from '../contracts/contracts';

// Both settings on, this window attached to nothing — the out-of-the-box install (R19). Every
// assertion that is not about the settings or the attachment passes this.
const OPEN_ON: OpenActions = { ssh: true, tunnel: true };

// A deployment that composes one transport, the other, or both. `enabled` is deployment-wide, so
// these are properties of the snapshot and never of one row (R18).
function composing(
  overrides: { sshd?: boolean; codeTunnel?: boolean },
  env: Environment = environment()
): Environment {
  return {
    ...env,
    capabilities: {
      ...env.capabilities,
      sshd: { ...env.capabilities.sshd, enabled: overrides.sshd === true },
      codeTunnel: { ...env.capabilities.codeTunnel, enabled: overrides.codeTunnel === true },
    },
  };
}

function environment(overrides: Partial<Environment> = {}): Environment {
  return {
    envId: 'env-a',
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
      editor: { state: 'none', address: null, basePath: '/code/env-a', opens: null },
      fleetAdmin: { enabled: false },
      github: { level: 'rw' },
      samba: { enabled: true },
      sshd: { enabled: false },
    },
    endpoints: { host: 'env-a.home', dnsName: 'env-a.home' },
    memoryLimit: '8Gi',
    storage: { envFolder: '/envs/env-a' },
    createdAt: '2026-08-01T09:00:00Z',
    updatedAt: '2026-08-01T09:00:00Z',
    lastEnvActivity: null,
    managedBy: null,
    ...overrides,
  };
}

// R16: ONE slot, following the status. The bot's own reading of each state
// (bot/docs/ux/button-rows.md): the graceful path where there is one, and Kill — the zero-grace
// escape — wherever a transition is what the operator would be stuck on.
test('the lifecycle slot carries one verb per status', () => {
  assert.deepStrictEqual(lifecycleSlot('running'), ['stop']);
  assert.deepStrictEqual(lifecycleSlot('stopped'), ['start']);
  assert.deepStrictEqual(lifecycleSlot('provisioning'), ['kill']);
  assert.deepStrictEqual(lifecycleSlot('starting'), ['kill']);
  assert.deepStrictEqual(lifecycleSlot('stopping'), ['kill']);
});

// The 2026-08-28 ruling on R16: `error` is the one state that bends the one-slot rule. The bot
// offers both there, and an environment that errored with a pod still up is exactly what Kill
// exists for — Kill is nowhere else on the row, so dropping it would lose the verb outright.
test('error is the one state carrying two, Retry then Kill', () => {
  assert.deepStrictEqual(lifecycleSlot('error'), ['retry', 'kill']);
});

// A deleting environment is on its way out: the slot renders inert rather than moving.
test('a deleting environment offers no lifecycle verb', () => {
  assert.deepStrictEqual(lifecycleSlot('deleting'), []);
});

// The slot is what carries Kill and Retry, so neither may fall to the overflow: every status the
// contract defines resolves through the same table.
test('every status resolves to a slot', () => {
  const statuses: EnvStatus[] = [
    'provisioning',
    'running',
    'stopping',
    'stopped',
    'starting',
    'deleting',
    'error',
  ];
  for (const status of statuses) {
    assert.ok(Array.isArray(lifecycleSlot(status)), status + ' resolves to no slot');
  }
});

// The context menu's four verbs, gated by status verb for verb as the bot's own env-detail
// keyboards are (bot/docs/ux/button-rows.md): Restart on `running`, Reset on `stopped`, Delete on
// every status but `stopping`, Rename on every status but `deleting`. Every status is written out,
// so a verb offered where the bot offers none reddens here.
test('the context menu carries the bot gate, status by status', () => {
  assert.deepStrictEqual(contextMenuVerbs('running'), ['restart', 'delete', 'rename']);
  assert.deepStrictEqual(contextMenuVerbs('stopped'), ['reset', 'delete', 'rename']);
  assert.deepStrictEqual(contextMenuVerbs('error'), ['delete', 'rename']);
  assert.deepStrictEqual(contextMenuVerbs('provisioning'), ['delete', 'rename']);
  assert.deepStrictEqual(contextMenuVerbs('starting'), ['delete', 'rename']);
  assert.deepStrictEqual(contextMenuVerbs('stopping'), ['rename']);
  assert.deepStrictEqual(contextMenuVerbs('deleting'), ['delete']);
});

// The row's `contextValue` is what the host matches its menu entries against: the kind marker
// leading it, then one token per verb the row offers.
test('the context value leads with the row kind and carries the slot', () => {
  assert.strictEqual(
    environmentContextValue(environment({ status: 'stopped' }), OPEN_ON, false),
    ENVIRONMENT_ROW_CONTEXT + ' start reset delete rename'
  );
  assert.strictEqual(
    environmentContextValue(environment({ status: 'error' }), OPEN_ON, false),
    ENVIRONMENT_ROW_CONTEXT + ' retry kill delete rename'
  );
  assert.strictEqual(
    environmentContextValue(environment({ status: 'deleting' }), OPEN_ON, false),
    ENVIRONMENT_ROW_CONTEXT + ' delete'
  );
});

// The tokens the "Open environment…" pick reads a row's verbs off are the context value's own,
// after its kind marker.
test('the row tokens are the context value after its kind marker', () => {
  const statuses: EnvStatus[] = [
    'provisioning',
    'running',
    'stopping',
    'stopped',
    'starting',
    'deleting',
    'error',
  ];
  for (const status of statuses) {
    const env = composing({ sshd: true, codeTunnel: true }, environment({ status }));
    assert.strictEqual(
      environmentContextValue(env, OPEN_ON, false),
      [ENVIRONMENT_ROW_CONTEXT, ...environmentRowTokens(env, OPEN_ON, false)].join(' '),
      status
    );
  }
  assert.deepStrictEqual(environmentRowTokens(composing({ sshd: true }), OPEN_ON, false), [
    SSH_OPEN_TOKEN,
    SSH_OPEN_NEW_TOKEN,
    'stop',
    CREATE_SESSION_TOKEN,
    'samba',
    'restart',
    'delete',
    'rename',
  ]);
});

// A start this window sent and the controller has not answered takes Start off the row and touches
// nothing else. Only Start gives way: a status that moved under the press offers what it always
// does.
test('a pending start takes Start off the row and nothing else', () => {
  assert.strictEqual(
    environmentContextValue(environment({ status: 'stopped' }), OPEN_ON, true),
    ENVIRONMENT_ROW_CONTEXT + ' reset delete rename'
  );
  const statuses: EnvStatus[] = [
    'provisioning',
    'running',
    'stopping',
    'starting',
    'deleting',
    'error',
  ];
  for (const status of statuses) {
    assert.deepStrictEqual(
      environmentRowTokens(environment({ status }), OPEN_ON, true),
      environmentRowTokens(environment({ status }), OPEN_ON, false),
      status
    );
  }
});

// The Samba token rides the same three gates the hover's SMB line runs, so the button and the line
// that names the share appear together or not at all.
test('the samba token follows the share, not the status alone', () => {
  assert.strictEqual(
    environmentContextValue(environment(), OPEN_ON, false),
    ENVIRONMENT_ROW_CONTEXT + ' stop ' + CREATE_SESSION_TOKEN + ' samba restart delete rename'
  );
  assert.strictEqual(
    environmentContextValue(environment({ status: 'stopped' }), OPEN_ON, false),
    ENVIRONMENT_ROW_CONTEXT + ' start reset delete rename'
  );
  assert.strictEqual(
    environmentContextValue(
      environment({
        capabilities: { ...environment().capabilities, samba: { enabled: false } },
      }),
      OPEN_ON,
      false
    ),
    ENVIRONMENT_ROW_CONTEXT + ' stop ' + CREATE_SESSION_TOKEN + ' restart delete rename'
  );
  assert.strictEqual(
    environmentContextValue(
      environment({ endpoints: { host: null, dnsName: null } }),
      OPEN_ON,
      false
    ),
    ENVIRONMENT_ROW_CONTEXT + ' stop ' + CREATE_SESSION_TOKEN + ' restart delete rename'
  );
});

// --- the open pairs (R17-R19, R22) ----------------------------------------------------------

// R17/R18: one pair per transport, and a pair is present iff the DEPLOYMENT composes it.
// `enabled` mirrors the controller's own config, so a pair appears and disappears fleet-wide.
test('a pair rides the deployment capability, one per transport', () => {
  assert.deepStrictEqual(openTokens(composing({}), OPEN_ON), []);
  assert.deepStrictEqual(openTokens(composing({ sshd: true }), OPEN_ON), [
    SSH_OPEN_TOKEN,
    SSH_OPEN_NEW_TOKEN,
  ]);
  assert.deepStrictEqual(openTokens(composing({ codeTunnel: true }), OPEN_ON), [
    TUNNEL_OPEN_TOKEN,
    TUNNEL_OPEN_NEW_TOKEN,
  ]);
  // R23: SSH first, so the four-button row reads the same way round every time.
  assert.deepStrictEqual(openTokens(composing({ sshd: true, codeTunnel: true }), OPEN_ON), [
    SSH_OPEN_TOKEN,
    SSH_OPEN_NEW_TOKEN,
    TUNNEL_OPEN_TOKEN,
    TUNNEL_OPEN_NEW_TOKEN,
  ]);
});

// R19: the settings gate visibility and INTERSECT with the capability — a pair shows iff the
// deployment composes that transport and its setting is on. A setting cannot conjure a pair the
// deployment does not compose.
test('a setting can only take a pair away, never add one', () => {
  const both = composing({ sshd: true, codeTunnel: true });

  assert.deepStrictEqual(openTokens(both, { ssh: false, tunnel: true }), [
    TUNNEL_OPEN_TOKEN,
    TUNNEL_OPEN_NEW_TOKEN,
  ]);
  assert.deepStrictEqual(openTokens(both, { ssh: true, tunnel: false }), [
    SSH_OPEN_TOKEN,
    SSH_OPEN_NEW_TOKEN,
  ]);
  assert.deepStrictEqual(openTokens(both, { ssh: false, tunnel: false }), []);
  assert.deepStrictEqual(openTokens(composing({}), { ssh: true, tunnel: true }), []);
});

// An environment reached at no host has no SSH link to open. The tunnel's relay needs no host.
test('the ssh pair takes a host and the tunnel pair does not', () => {
  const both = composing({ sshd: true, codeTunnel: true });
  const at = (host: string | null): Environment => ({
    ...both,
    endpoints: { host, dnsName: null },
  });

  assert.deepStrictEqual(openTokens(at(null), OPEN_ON), [TUNNEL_OPEN_TOKEN, TUNNEL_OPEN_NEW_TOKEN]);
  assert.deepStrictEqual(openTokens(at('192.0.2.37'), OPEN_ON), openTokens(both, OPEN_ON));
});

// R18: liveness is what the buttons ACT on, never what hides them. A pair on a running environment
// whose transport is down is the same pair as one on a running environment whose transport is up.
test('transport liveness gates nothing', () => {
  const down = composing({ sshd: true, codeTunnel: true });
  const live: Environment = {
    ...down,
    capabilities: {
      ...down.capabilities,
      sshd: { enabled: true, state: 'running' },
      codeTunnel: { enabled: true, state: 'active' },
    },
  };
  assert.deepStrictEqual(openTokens(down, OPEN_ON), openTokens(live, OPEN_ON));
  assert.deepStrictEqual(openTokens(live, OPEN_ON), [
    SSH_OPEN_TOKEN,
    SSH_OPEN_NEW_TOKEN,
    TUNNEL_OPEN_TOKEN,
    TUNNEL_OPEN_NEW_TOKEN,
  ]);
});

// The 2026-08-31 ruling on R3: both pairs are offered on `running` and on nothing else — the same
// footing create-session and the Samba folder are already on. The gate is that ruling, not a claim
// that every other status is a row without a pod: an errored environment may still hold one. Every
// status is written out, so a pair that came back on one of them reddens here.
test('both pairs are offered on running and on no other status', () => {
  const both = composing({ sshd: true, codeTunnel: true });
  const elsewhere: EnvStatus[] = [
    'provisioning',
    'starting',
    'stopping',
    'stopped',
    'deleting',
    'error',
  ];

  assert.deepStrictEqual(openTokens(both, OPEN_ON), [
    SSH_OPEN_TOKEN,
    SSH_OPEN_NEW_TOKEN,
    TUNNEL_OPEN_TOKEN,
    TUNNEL_OPEN_NEW_TOKEN,
  ]);
  for (const status of elsewhere) {
    assert.deepStrictEqual(
      openTokens({ ...both, status }, OPEN_ON),
      [],
      status + ' still offers an open button'
    );
  }
});

// R3: on the attached row the WHOLE pair for the transport this window came in over is dropped —
// the arrow opens the folder this window already holds, and the new-window button only focuses the
// window that is already there. The other transport's pair reaches the same environment on a
// different authority and is neither, so it stays in full.
test('the attached row drops that whole pair and keeps the other', () => {
  const both = composing({ sshd: true, codeTunnel: true });

  assert.deepStrictEqual(openTokens(both, { ...OPEN_ON, attachedOver: 'ssh' }), [
    TUNNEL_OPEN_TOKEN,
    TUNNEL_OPEN_NEW_TOKEN,
  ]);
  assert.deepStrictEqual(openTokens(both, { ...OPEN_ON, attachedOver: 'tunnel' }), [
    SSH_OPEN_TOKEN,
    SSH_OPEN_NEW_TOKEN,
  ]);
});

// The tokens lead the row's value, ahead of the lifecycle slot — the order the manifest's `@N`
// numbers put the buttons in.
test('the open tokens lead the context value', () => {
  assert.strictEqual(
    environmentContextValue(composing({ sshd: true }), OPEN_ON, false),
    ENVIRONMENT_ROW_CONTEXT +
      ' ' +
      SSH_OPEN_TOKEN +
      ' ' +
      SSH_OPEN_NEW_TOKEN +
      ' stop ' +
      CREATE_SESSION_TOKEN +
      ' samba restart delete rename'
  );
});

test('the share is on the host the env is reached at, under the three gates', () => {
  const unnamed = (host: string | null): Environment =>
    environment({ endpoints: { host, dnsName: null } });

  assert.strictEqual(sambaHost(environment()), 'env-a.home');
  assert.strictEqual(sambaHost(unnamed('192.0.2.37')), '192.0.2.37');
  assert.strictEqual(sambaHost(unnamed(null)), undefined);
  assert.strictEqual(sambaHost(environment({ status: 'starting' })), undefined);
});

// The share of the environment every test here is written over, in the form Windows reads.
const UNC = '\\\\env-a.home\\work';

// R39/#808: written for Windows and Linux both. Both platforms hand a URL to the desktop's own
// opener; Windows carries the UNC path beside it, which is the probe's subject and the copy-path
// button's text and reaches no opener. NEITHER prompt was exercised on a real desktop; the check is
// the operator's (R44).
test('the share is opened in the form each platform takes', () => {
  assert.deepStrictEqual(sambaTarget(environment(), 'win32'), {
    url: 'file://env-a.home/work',
    uncPath: '\\\\env-a.home\\work',
  });
  assert.deepStrictEqual(sambaTarget(environment(), 'linux'), {
    url: 'smb://env-a.home/work',
  });
});

// The share is fixed at `/work` and carries no username: the share is authenticated and the client
// prompts for the account, so baking one in only makes the path wrong for everyone else.
test('the share carries no username and nothing but /work', () => {
  for (const platform of ['win32', 'linux']) {
    const target = sambaTarget(environment(), platform);
    assert.ok(target !== undefined);
    for (const form of [target.url, target.uncPath].filter((one) => one !== undefined)) {
      assert.match(form, /[\\/]work$/);
      assert.ok(!form.includes('@'), form);
    }
  }
});

// #808: a share that answered opens, and nothing else about the press is decided here.
test('a reachable share opens', () => {
  assert.deepStrictEqual(shareAccess(UNC, { outcome: 'reachable' }), { action: 'open' });
});

// The failure is NOT classified and carries no token of its own: which exit means "reachable but
// not authenticated" could not be established from any environment here, and the command's own
// output is locale-dependent — so every failure reads the same and takes the same instructions.
test('a failed probe names the path and the way in by hand, and nothing else', () => {
  assert.deepStrictEqual(shareAccess(UNC, { outcome: 'failed' }), {
    action: 'instruct',
    message:
      'KubeCoder: could not reach \\\\env-a.home\\work.' +
      ' Open Explorer and paste the path into its address bar.',
  });
});

// The ceiling's reason slot carries the wait rather than a code, since no error was raised — the
// share simply never answered.
test('the ceiling says how long it waited and carries no code', () => {
  assert.deepStrictEqual(shareAccess(UNC, { outcome: 'timed-out' }), {
    action: 'instruct',
    message:
      'KubeCoder: could not reach \\\\env-a.home\\work — no answer within 60 seconds.' +
      ' Open Explorer and paste the path into its address bar.',
  });
});

// A cancelled probe is not a failed one: the operator ended a wait that was still running, so the
// message says that and carries no code.
test('a cancelled probe says it was still connecting', () => {
  assert.deepStrictEqual(shareAccess(UNC, { outcome: 'cancelled' }), {
    action: 'instruct',
    message:
      'KubeCoder: stopped waiting for \\\\env-a.home\\work — it was still connecting.' +
      ' Open Explorer and paste the path into its address bar.',
  });
});

// The operator's floor for the ceiling was thirty seconds, and the notice is the wait a prompt
// share never draws — so the two are ordered and the ceiling clears the floor.
test('the probe waits past the operator floor and notices before it', () => {
  assert.ok(SHARE_PROBE_CEILING_MS >= 30000, String(SHARE_PROBE_CEILING_MS));
  assert.ok(SHARE_PROBE_NOTICE_MS < SHARE_PROBE_CEILING_MS);
});

// No share, no button — and no target either: the gates are read once, in one place.
test('an environment with no share opens nothing on either platform', () => {
  const stopped = environment({ status: 'stopped' });
  assert.strictEqual(sambaTarget(stopped, 'win32'), undefined);
  assert.strictEqual(sambaTarget(stopped, 'linux'), undefined);
});

// The affirmative is the one label the extension authors — a modal draws its own Cancel — and it
// names the verb, so the pair reads as the question and its answer.
test('each destructive verb confirms with its own copy', () => {
  const verbs: ConfirmedVerb[] = ['kill', 'restart', 'reset', 'delete'];
  const details = new Set<string>();
  for (const verb of verbs) {
    const copy = confirmation(verb, 'alpha');
    assert.ok(copy.message.includes('alpha'), verb + ' does not name the environment');
    assert.ok(copy.message.endsWith('?'), verb + ' does not ask');
    assert.strictEqual(copy.message, copy.affirmative + ' alpha?');
    details.add(copy.detail);
  }
  assert.strictEqual(details.size, verbs.length, 'two verbs share one body copy');
});

// The body copy is part of the language, not boilerplate (bot/docs/ux/confirmations.md, the
// SEMANTIC reference): each names exactly what THAT verb destroys.
test('the confirmation copy states what each verb costs', () => {
  assert.match(confirmation('kill', 'alpha').detail, /force-removed/);
  assert.match(confirmation('restart', 'alpha').detail, /running sessions/);
  assert.match(confirmation('reset', 'alpha').detail, /\/work/);
  assert.match(confirmation('delete', 'alpha').detail, /its load-balancer address and its DNS name\./);
});

// Delete states that the shared home survives; reset deliberately omits it, because reset never
// touches the shared home and mentioning it would only add noise.
test('delete names the shared home and reset does not', () => {
  assert.match(confirmation('delete', 'alpha').detail, /shared home/);
  assert.doesNotMatch(confirmation('reset', 'alpha').detail, /shared home/);
});

// R16: the create-session sparkle is on a RUNNING row and no other. Every route in the
// worker-proxied family answers `409 conflict` at any other status, so the button would have
// nothing to do — the same fact that decides which rows carry a twistie at all.
test('the create-session token is on a running row and no other', () => {
  for (const status of ['running', 'stopped', 'error', 'provisioning', 'starting', 'stopping', 'deleting'] as EnvStatus[]) {
    assert.strictEqual(
      environmentContextValue(environment({ status }), OPEN_ON, false).split(' ').includes(CREATE_SESSION_TOKEN),
      status === 'running',
      status + ' carries the wrong create-session token'
    );
  }
});

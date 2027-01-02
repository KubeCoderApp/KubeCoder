import { test } from 'node:test';
import * as assert from 'node:assert';
import {
  REMOTE_URI_SCHEME,
  remoteTarget,
  sshAttachment,
  tunnelCandidates,
  windowAuthority,
} from '../lib/open';
import type { Environment, TunnelState } from '../contracts/contracts';

function environment(envId: string, overrides: Partial<Environment> = {}): Environment {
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
      codeTunnel: { enabled: true },
      editor: { state: 'none', address: null, basePath: '/code/' + envId, opens: null },
      fleetAdmin: { enabled: false },
      github: { level: 'rw' },
      samba: { enabled: false },
      sshd: { enabled: true },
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

function tunnelling(envId: string, state: TunnelState): Environment {
  const base = environment(envId);
  return {
    ...base,
    capabilities: { ...base.capabilities, codeTunnel: { enabled: true, state } },
  };
}

// --- the deep link, rewritten ---------------------------------------------------------------

// The SSH deep link (controller/src/kubecoder_controller/store.py), as the controller's `307`
// hands it over. The handler prefix becomes the scheme, the relative path gets its leading slash
// back, and `windowId=_blank` goes — that query is what forces a new window, so keeping it would
// make the in-window half impossible.
test('an ssh deep link becomes a remote folder URI', () => {
  assert.deepStrictEqual(
    remoteTarget('vscode://vscode-remote/ssh-remote+ubuntu@env-a.home/work/proj?windowId=_blank'),
    { authority: 'ssh-remote+ubuntu@env-a.home', path: '/work/proj' }
  );
});

// The tunnel's, whose authority carries a controller-minted name that is on no surface-① field —
// which is the whole reason the redirect is read rather than the URI composed.
test('a tunnel deep link becomes a remote folder URI', () => {
  assert.deepStrictEqual(
    remoteTarget('vscode://vscode-remote/tunnel+kubecoder-a1b2c3/work/proj?windowId=_blank'),
    { authority: 'tunnel+kubecoder-a1b2c3', path: '/work/proj' }
  );
});

// The single-`.code-workspace` case: the worker points the path at the FILE when exactly one sits
// in the project root, which is an in-pod scan no client can reproduce. Nothing here treats it
// specially — the path crosses whole, which is what makes that case work at all.
test('a launch path naming a workspace file crosses whole', () => {
  assert.deepStrictEqual(
    remoteTarget(
      'vscode://vscode-remote/tunnel+kubecoder-a1b2c3/work/proj/proj.code-workspace?windowId=_blank'
    ),
    { authority: 'tunnel+kubecoder-a1b2c3', path: '/work/proj/proj.code-workspace' }
  );
});

// A deep link with no query at all is the same link: the query is dropped, not required.
test('a link with no query rewrites the same way', () => {
  assert.deepStrictEqual(remoteTarget('vscode://vscode-remote/tunnel+x/work/proj'), {
    authority: 'tunnel+x',
    path: '/work/proj',
  });
});

// Anything not in the shape the two capabilities build is not a link this window can open, and
// says so rather than composing something.
test('a link in any other shape opens nothing', () => {
  assert.strictEqual(remoteTarget(''), undefined);
  assert.strictEqual(remoteTarget('https://kubecoder.home/environments/env-a/ssh/open'), undefined);
  assert.strictEqual(remoteTarget('vscode://vscode-remote/'), undefined);
  assert.strictEqual(remoteTarget('vscode://vscode-remote/tunnel+x'), undefined);
  assert.strictEqual(remoteTarget('vscode://ms-vscode-remote.remote-ssh/x/y'), undefined);
});

// The scheme the rewritten URI is opened on, pinned: it is half of what `vscode.openFolder` needs
// and it is the same string the deep-link prefix is built from.
test('the remote scheme is the one the handler prefix names', () => {
  assert.strictEqual(REMOTE_URI_SCHEME, 'vscode-remote');
});

// --- which environment this window is attached to --------------------------------------------

// The window's authority classifies the transport. Anything else — including a window with no
// folder open — is a window attached to neither, which is the right answer rather than a fallback.
test('the window authority classifies the transport', () => {
  assert.deepStrictEqual(windowAuthority('ssh-remote+ubuntu@env-a.home'), {
    transport: 'ssh',
    authority: 'ssh-remote+ubuntu@env-a.home',
  });
  assert.deepStrictEqual(windowAuthority('tunnel+kubecoder-a1b2c3'), {
    transport: 'tunnel',
    authority: 'tunnel+kubecoder-a1b2c3',
  });
  assert.strictEqual(windowAuthority(undefined), undefined);
  assert.strictEqual(windowAuthority(''), undefined);
  assert.strictEqual(windowAuthority('wsl+Ubuntu'), undefined);
  assert.strictEqual(windowAuthority('dev-container+abcdef'), undefined);
});

// R22's ruling: the environment comes off the AUTHORITY matched against the snapshot, so a fleet
// with two environments open marks the one this window is really in and no other.
test('an ssh window resolves to the environment its authority names', () => {
  const fleet = [environment('env-a'), environment('env-b'), environment('env-c')];

  assert.strictEqual(sshAttachment('ssh-remote+ubuntu@env-b.home', fleet), 'env-b');
  assert.strictEqual(sshAttachment('ssh-remote+ubuntu@env-z.home', fleet), undefined);
  assert.strictEqual(sshAttachment('ssh-remote+ubuntu@env-b.home', []), undefined);
});

// The user in the authority is the worker's constant, and an operator's own `Host` stanza may name
// another; DNS is case-insensitive either way. Neither may cost the match.
test('the user and the case of an ssh authority do not decide the match', () => {
  const fleet = [environment('env-a')];

  assert.strictEqual(sshAttachment('ssh-remote+env-a.home', fleet), 'env-a');
  assert.strictEqual(sshAttachment('ssh-remote+someone@ENV-A.home', fleet), 'env-a');
});

// The host decides, and not the name: an environment without a DNS name is reached at its address,
// and a window on that address is attached to it.
test('a window on an address matches the environment reached at it', () => {
  const fleet = [
    environment('env-a', { endpoints: { host: '192.0.2.37', dnsName: null } }),
    environment('env-b', { endpoints: { host: '192.0.2.38', dnsName: 'env-b.home' } }),
  ];

  assert.strictEqual(sshAttachment('ssh-remote+ubuntu@192.0.2.37', fleet), 'env-a');
  assert.strictEqual(sshAttachment('ssh-remote+ubuntu@env-b.home', fleet), undefined);
});

// An environment that is reached at nothing matches nothing, the empty authority of a window that
// never had one included.
test('an environment without a host matches no window', () => {
  const fleet = [environment('env-a', { endpoints: { host: null, dnsName: null } })];

  assert.strictEqual(sshAttachment('ssh-remote+ubuntu@', fleet), undefined);
  assert.strictEqual(sshAttachment('ssh-remote+ubuntu@null', fleet), undefined);
});

// The tunnel authority has no surface-① counterpart, so the candidates are the environments whose
// tunnel is ACTIVE — the only ones the redirect route answers for at all.
test('only an active tunnel is a candidate to probe', () => {
  const fleet = [
    tunnelling('env-a', 'inactive'),
    tunnelling('env-b', 'active'),
    tunnelling('env-c', 'starting'),
    tunnelling('env-d', 'login_required'),
    tunnelling('env-e', 'active'),
    environment('env-f'),
  ];
  assert.deepStrictEqual(tunnelCandidates(fleet), ['env-b', 'env-e']);
  assert.deepStrictEqual(tunnelCandidates([]), []);
});

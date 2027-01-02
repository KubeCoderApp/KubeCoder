import { test } from 'node:test';
import * as assert from 'node:assert';
import type { Environment } from '../contracts/contracts';
import { ENV_ROW_SCHEME, environmentResourceUri, environmentTooltip, statusIcon } from '../lib/env-row';

// An environment as the wire delivers one. Every required field is here so the fixture is a
// snapshot rather than a cast, and each test states only what it is about.
function environment(overrides: Partial<Environment> = {}): Environment {
  return {
    envId: 'kubecoder-a1b2c3',
    name: 'alpha',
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
      editor: { state: 'none', address: null, basePath: '/code/kubecoder-a1b2c3', opens: null },
      fleetAdmin: { enabled: false },
      github: { level: 'rw' },
      samba: { enabled: false },
      sshd: { enabled: false },
    },
    endpoints: { host: 'kubecoder-a1b2c3.home', dnsName: 'kubecoder-a1b2c3.home' },
    memoryLimit: '8Gi',
    storage: { envFolder: '/envs/kubecoder-a1b2c3' },
    createdAt: '2026-08-01T09:00:00Z',
    updatedAt: '2026-08-01T09:00:00Z',
    lastEnvActivity: null,
    managedBy: null,
    ...overrides,
  };
}

// The hover as a test reads it: one entry per rendered line, the hard breaks undone.
function lines(env: Environment): string[] {
  return environmentTooltip(env).split('  \n');
}

// --- the icon -----------------------------------------------------------------------------

test('every status carries its own icon and colour', () => {
  const seen = (
    ['provisioning', 'running', 'stopping', 'stopped', 'starting', 'deleting', 'error'] as const
  ).map((status) => statusIcon(environment({ status }), false));

  assert.deepStrictEqual(seen, [
    { icon: 'tools', color: 'charts.blue' },
    { icon: 'vm-running', color: 'charts.green' },
    { icon: 'stop-circle', color: 'charts.blue' },
    { icon: 'vm-outline', color: 'disabledForeground' },
    { icon: 'play-circle', color: 'charts.blue' },
    { icon: 'trash', color: 'charts.blue' },
    { icon: 'error', color: 'charts.red' },
  ]);
  assert.strictEqual(new Set(seen.map((one) => one.icon)).size, seen.length);
});

// The bot's rule, mirrored: the row cannot read healthy while the hover reports a problem.
test('a running env carrying a warning takes the warning icon', () => {
  const env = environment({ issues: [{ severity: 'warning', title: 'the worker is stale' }] });

  assert.deepStrictEqual(statusIcon(env, false), { icon: 'warning', color: 'charts.yellow' });
});

// Warnings only. An `error` entry on a running env is the bot's own carve-out — the ⚠️ swap is
// keyed on the warning severity alone — and the transient and paused icons each say something the
// triangle would displace.
test('only a warning displaces a running icon, and only on a running env', () => {
  const erroring = environment({ issues: [{ severity: 'error', title: 'setup failed' }] });
  const stopped = environment({
    status: 'stopped',
    issues: [{ severity: 'warning', title: 'dead weight' }],
  });

  assert.deepStrictEqual(statusIcon(erroring, false), { icon: 'vm-running', color: 'charts.green' });
  assert.deepStrictEqual(
    statusIcon(stopped, false),
    { icon: 'vm-outline', color: 'disabledForeground' }
  );
});

// A start this window sent and the controller has not answered spins the stopped row in its own
// grey. Once the stream moves the env off `stopped`, its new status's icon takes over.
test('a pending start spins a stopped row in the stopped grey', () => {
  assert.deepStrictEqual(statusIcon(environment({ status: 'stopped' }), true), {
    icon: 'loading~spin',
    color: 'disabledForeground',
  });
  assert.deepStrictEqual(statusIcon(environment({ status: 'starting' }), true), {
    icon: 'play-circle',
    color: 'charts.blue',
  });
});

// --- the resource identity ----------------------------------------------------------------

test('a row addresses itself under the extension scheme', () => {
  assert.strictEqual(
    environmentResourceUri(environment().envId),
    ENV_ROW_SCHEME + ':/kubecoder-a1b2c3'
  );
  assert.notStrictEqual(
    environmentResourceUri('other-000000'),
    environmentResourceUri(environment().envId)
  );
});

// --- the header ---------------------------------------------------------------------------

test('the header leads with the status word', () => {
  assert.strictEqual(lines(environment({ status: 'starting' }))[0], '**Starting…**');
  assert.strictEqual(lines(environment({ status: 'stopped' }))[0], '**Stopped**');
});

test('recovery mode and the status reason ride the header', () => {
  const env = environment({ mode: 'recovery', statusReason: 'config rejected' });

  assert.strictEqual(
    lines(env)[0],
    '**Running** · **Recovery mode** — config rejected'
  );
});

// --- the label and the meta line ----------------------------------------------------------

test('the env id rides its own line only when a name is set', () => {
  assert.deepStrictEqual(lines(environment()).slice(1, 4), [
    '**alpha**',
    'kubecoder\\-a1b2c3',
    'KubeCoderApp/KubeCoder · default',
  ]);
  assert.deepStrictEqual(lines(environment({ name: null })).slice(1, 3), [
    '**kubecoder\\-a1b2c3**',
    'KubeCoderApp/KubeCoder · default',
  ]);
});

test('the meta line carries the ref only when the snapshot has one', () => {
  assert.strictEqual(lines(environment({ ref: 'main' }))[3], 'KubeCoderApp/KubeCoder · main · default');
});

// A managed environment names its client on the line after the meta line; the operator's own
// carries no such line.
test('a managed environment names the client that manages it', () => {
  assert.deepStrictEqual(lines(environment({ managedBy: 'pilot_app' })).slice(3, 5), [
    'KubeCoderApp/KubeCoder · default',
    'Managed by pilot\\_app',
  ]);
  assert.ok(!environmentTooltip(environment()).includes('Managed by'));
});

// --- the issues channel -------------------------------------------------------------------

test('an issue leads with its severity word, and carries its detail and time', () => {
  const env = environment({
    issues: [
      {
        severity: 'error',
        title: 'the pod is gone',
        detail: 'evicted by the kubelet',
        time: '2026-08-27T14:05:00Z',
      },
      { severity: 'warning', title: 'dead weight' },
    ],
  });

  assert.deepStrictEqual(lines(env).slice(4), [
    '**Error:** the pod is gone — evicted by the kubelet (2026-08-27 14:05 UTC)',
    '**Warning:** dead weight',
  ]);
});

// The stamp is converted to UTC, so its suffix is true whatever offset arrived on the wire.
test('an issue time is converted to UTC', () => {
  const env = environment({
    issues: [{ severity: 'warning', title: 'stale', time: '2026-08-27T16:05:00+02:00' }],
  });

  assert.match(lines(env)[4], /\(2026-08-27 14:05 UTC\)$/);
});

// Not gated on status: dead weight and a stale worker are warnings on a perfectly running env.
test('a running env still shows its issues', () => {
  const env = environment({ issues: [{ severity: 'warning', title: 'dead weight' }] });

  assert.ok(lines(env).some((line) => line.includes('dead weight')));
});

test('an env with no issues renders no issue lines', () => {
  assert.deepStrictEqual(lines(environment({ issues: [] })).length, 4);
  assert.deepStrictEqual(lines(environment()).length, 4);
});

// --- the setup section --------------------------------------------------------------------

// The in-flight branch keys off a per-step `running`, not `overall`: the worker continues through
// failures, so `overall` is already `failed` while later steps are still going.
test('a running step is shown even though overall has already failed', () => {
  const env = environment({
    setup: {
      overall: 'failed',
      steps: [
        { name: 'deps', command: 'npm ci', status: 'failed' },
        { name: 'build', command: 'npm run build', status: 'running' },
      ],
    },
  });

  assert.deepStrictEqual(lines(env).slice(4), ['Setup running: `npm run build`']);
});

test('a succeeded setup is one line', () => {
  const env = environment({ setup: { overall: 'succeeded', steps: [] } });

  assert.deepStrictEqual(lines(env).slice(4), ['Setup succeeded']);
});

test('a failed setup lists each failed command and its whole output tail', () => {
  const env = environment({
    setup: {
      overall: 'failed',
      steps: [
        { name: 'deps', command: 'npm ci', status: 'failed', outputTail: 'ERR!\nnot found' },
        { name: 'lint', command: 'ruff check', status: 'succeeded' },
        { name: 'build', command: 'npm run build', status: 'failed' },
      ],
    },
  });

  assert.deepStrictEqual(lines(env).slice(4), [
    'Setup failed:',
    '• `npm ci`',
    '```\nERR!\nnot found\n```',
    '• `npm run build`',
  ]);
});

test('a failed setup with no failed step is still reported', () => {
  const env = environment({ setup: { overall: 'failed', steps: [] } });

  assert.deepStrictEqual(lines(env).slice(4), ['Setup failed']);
});

// A command carrying a backtick has to survive the span rather than close it early.
test('a command carrying backticks is fenced wide enough to hold them', () => {
  const env = environment({
    setup: {
      overall: 'running',
      steps: [{ name: 'echo', command: 'echo `date`', status: 'running' }],
    },
  });

  assert.deepStrictEqual(lines(env).slice(4), ['Setup running: `` echo `date` ``']);
});

// --- the port links -----------------------------------------------------------------------

test('the ports list the app ports and every service exposed port', () => {
  const env = environment({
    ports: [
      { name: 'web', port: 8080, type: 'http', url: 'https://web.kubecoder.home/' },
      { name: 'db', port: 5432, type: 'tcp', url: 'kubecoder-a1b2c3.home:5432' },
      { name: 'quiet', port: 9000, type: 'tcp' },
    ],
    services: [
      {
        name: 'redis',
        state: 'running',
        exposedPorts: [{ port: 6379, type: 'tcp', url: 'kubecoder-a1b2c3.home:6379' }],
        lastTermination: null,
      },
    ],
  });

  assert.deepStrictEqual(lines(env).slice(4), [
    '• [web :8080](https://web.kubecoder.home/)',
    '• db :5432: `kubecoder-a1b2c3.home:5432`',
    '• quiet :9000: `:9000`',
    '• redis :6379: `kubecoder-a1b2c3.home:6379`',
  ]);
});

// The ports are reachable only while the pod is up.
test('a stopped env lists no ports', () => {
  const env = environment({
    status: 'stopped',
    ports: [{ name: 'web', port: 8080, type: 'http', url: 'https://web.kubecoder.home/' }],
  });

  assert.deepStrictEqual(lines(env).slice(3), ['KubeCoderApp/KubeCoder · default']);
});

// No caps anywhere: the bot's '… and N more' tail exists for Telegram's message limit.
test('every port is listed, however many there are', () => {
  const env = environment({
    ports: Array.from({ length: 40 }, (_unused, at) => ({
      name: 'port' + at,
      port: 9000 + at,
      type: 'tcp' as const,
    })),
  });

  const rendered = lines(env).slice(4);
  assert.strictEqual(rendered.length, 40);
  assert.strictEqual(rendered[39], '• port39 :9039: `:9039`');
});

// A parenthesis in a surfaced link would end the destination early.
test('a link destination encodes what would end it', () => {
  const env = environment({ logsUrl: 'https://kubecoder.home/logs?q=(a b)' });

  assert.strictEqual(
    lines(env).at(-1),
    '[Open in Headlamp](https://kubecoder.home/logs?q=%28a%20b%29)'
  );
});

// --- Headlamp, and the lines that are NOT here ---------------------------------------------

// The bot renders this link only inside its setup-failed block; here it is a card fact of its
// own (R14), so a healthy env with a surfaced link shows it.
test('the Headlamp link renders whenever the snapshot carries one', () => {
  assert.strictEqual(
    lines(environment({ logsUrl: 'https://kubecoder.home/logs/kubecoder-a1b2c3' })).at(-1),
    '[Open in Headlamp](https://kubecoder.home/logs/kubecoder-a1b2c3)'
  );
  assert.ok(!environmentTooltip(environment()).includes('Headlamp'));
});

// Triage #709 took the SSH line off the bot's card, and the operator applied that here: an env
// whose sshd is up and surfaced still shows nothing of it.
test('no SSH line, however live the sshd is', () => {
  const env = environment({
    capabilities: {
      ...environment().capabilities,
      sshd: { enabled: true, state: 'running', url: 'https://kubecoder.home/ssh/open' },
    },
  });

  const tooltip = environmentTooltip(env);
  assert.ok(!tooltip.toLowerCase().includes('ssh'));
  assert.ok(!tooltip.includes('ubuntu@'));
});

// The row's folder button opens the share (env-actions.ts), so the hover does not repeat its
// address: an env whose share is composed and reachable still shows nothing of it.
test('no SMB line, however reachable the share is', () => {
  const enabled = { ...environment().capabilities, samba: { enabled: true } };

  const tooltip = environmentTooltip(environment({ capabilities: enabled }));
  assert.ok(!tooltip.includes('SMB'));
  assert.ok(!tooltip.includes('\\work'));
});

// --- no clamps, and prose that is prose ---------------------------------------------------

// Every clamp, cap and '… and N more' tail on the bot exists for Telegram's ~4096-char message
// limit. A hover has none, so each free string off the wire is asserted whole, one by one — a
// single "the long value is in there somewhere" would pass on any one of them surviving.
test('nothing is clamped', () => {
  const reason = 'r'.repeat(4000);
  const title = 't'.repeat(4000);
  const detail = 'd'.repeat(4000);
  const command = 'c'.repeat(4000);
  const tail = 'o'.repeat(4000);
  const env = environment({
    statusReason: reason,
    issues: [{ severity: 'error', title, detail }],
    setup: {
      overall: 'failed',
      steps: [{ name: 'deps', command, status: 'failed', outputTail: tail }],
    },
  });

  const rendered = lines(env);
  assert.strictEqual(rendered[0], '**Running** — ' + reason);
  assert.strictEqual(rendered[4], '**Error:** ' + title + ' — ' + detail);
  assert.deepStrictEqual(rendered.slice(5), [
    'Setup failed:',
    '• `' + command + '`',
    '```\n' + tail + '\n```',
  ]);
  assert.ok(!environmentTooltip(env).includes('…'));
});

test('operator-facing prose is escaped rather than read as markup', () => {
  const env = environment({ name: '_alpha_ *two*', repo: 'KubeCoderApp/Kube_Coder' });

  assert.deepStrictEqual(lines(env).slice(1, 4), [
    '**\\_alpha\\_ \\*two\\***',
    'kubecoder\\-a1b2c3',
    'KubeCoderApp/Kube\\_Coder · default',
  ]);
});

// --- the hover is text, not glyphs --------------------------------------------------------

// The hover is not handed to the host as an icon-bearing string (`supportThemeIcons`,
// extension.ts), and it cannot be: that flag iconifies every `$(name)` in the value, and the
// value carries wire text. A setup command's `$(date)` has no escape inside a code span — a
// backslash there is a backslash — so the only guard is that the string is never flagged, and
// that holds only while the card emits no `$(…)` of its own.
test('the card emits no theme-icon syntax of its own', () => {
  const env = environment({
    status: 'starting',
    mode: 'recovery',
    statusReason: 'still pulling',
    issues: [
      { severity: 'error', title: 'the pod is gone', detail: 'evicted' },
      { severity: 'warning', title: 'dead weight' },
    ],
    setup: {
      overall: 'failed',
      steps: [{ name: 'deps', command: 'npm ci', status: 'failed', outputTail: 'ERR!' }],
    },
    logsUrl: 'https://kubecoder.home/logs/kubecoder-a1b2c3',
  });

  assert.ok(!environmentTooltip(env).includes('$('), environmentTooltip(env));
});

// Shell substitution is the ordinary form of a setup command, and `date` is codicon-shaped: under
// an icon-bearing hover the operator would be shown `echo ` and a glyph, with the substitution
// gone from the text of the command they are reading to find out why the env is broken.
test('a shell substitution off the wire survives the hover as its own text', () => {
  const env = environment({
    setup: {
      overall: 'failed',
      steps: [
        { name: 'deps', command: 'echo $(date)', status: 'failed', outputTail: 'in $(pwd)' },
      ],
    },
    statusReason: 'boom $(error) here',
  });

  const rendered = lines(env);
  assert.strictEqual(rendered[0], '**Running** — boom $\\(error\\) here');
  assert.deepStrictEqual(rendered.slice(4), [
    'Setup failed:',
    '• `echo $(date)`',
    '```\nin $(pwd)\n```',
  ]);
});

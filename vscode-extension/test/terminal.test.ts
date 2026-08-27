import { test } from 'node:test';
import * as assert from 'node:assert';
import type { Terminal } from 'vscode';
import type { PanelDescriptor } from '../lib/plan';
import {
  buildTerminalOptions,
  sessionNameOfTerminal,
  SESSION_NAME_ENV_VAR,
} from '../lib/terminal';

// The one place a stand-in meets the declared parameter type. `sessionNameOfTerminal`
// takes the host's Terminal; every fixture here is the two members the guard reads and
// nothing else, and the degenerate pins below hand it even less — which is exactly what
// they assert. Widening the module's own signature would drop what they prove.
function asTerminal(stub: unknown): Terminal {
  return stub as Terminal;
}

// A live Terminal as the guard sees it: only `creationOptions` and `name` are read.
// `name` is set to something OTHER than the session name in most fixtures below, so
// a guard that regressed to reading the title would fail rather than pass by luck.
function terminal(creationOptions?: unknown, name?: string): Terminal {
  return asTerminal({ name: name === undefined ? 'some tab title' : name, creationOptions });
}

// A panel descriptor as produced by lib/plan.ts (plain data, no vscode). The argv is
// derived from the (possibly overridden) name the way lib/plan.ts derives it, so a
// fixture cannot drift into a name/argv pair the planner would never emit.
function panel(overrides: Partial<PanelDescriptor> = {}): PanelDescriptor {
  const base = Object.assign(
    { name: 'claude', cwd: '/work/proj', takeFocus: true },
    overrides
  );
  return Object.assign(
    { shellPath: 'kc', shellArgs: ['session', 'attach', base.name] },
    base
  );
}

// TS-03-01 — the terminal is created opted out of VS Code persistence.
test('builds terminal options that opt out of VS Code persistence', () => {
  const options = buildTerminalOptions(panel(), { id: 'sparkle' });
  assert.strictEqual(options.isTransient, true);
});

// TS-03-02 / CT-22 — cwd, the launch executable + argv, and the icon pass through
// unchanged; the descriptor's name does NOT become a tab title.
test('passes cwd, the launch fields, and iconPath through unchanged', () => {
  const icon = { id: 'sparkle' };
  const descriptor = panel({ name: 'claude-2', cwd: '/work/other' });
  const options = buildTerminalOptions(descriptor, icon);
  assert.strictEqual(options.cwd, '/work/other');
  assert.strictEqual(options.shellPath, 'kc');
  assert.deepStrictEqual(options.shellArgs, ['session', 'attach', 'claude-2']);
  // No static title: an API-provided name would suppress the OSC title updates the
  // tab exists to show (R5). The name reaches the terminal as the injected identity
  // instead, which is what the guards read.
  assert.strictEqual('name' in options, false);
  assert.ok(options.env);
  assert.strictEqual(options.env.KUBECODER_VSCODE_SESSION_NAME, 'claude-2');
  // The icon value is handed through by reference — it is constructed on the
  // extension.ts side (the only module allowed to import `vscode`).
  assert.strictEqual(options.iconPath, icon);
});

// TS-03-03 — the full options shape, including the persistence opt-out and the
// injected dedup identity.
//
// This assertion previously pinned `'env' in options === false`, citing an "EX-10 /
// no-injected-env rule". There is no such rule: EX-10 was slice 037's scoping
// constraint "preserve all other behaviour", and that slice injected no env because
// it was changing nothing else — not because injecting env was forbidden. No
// decision prohibits it. The exact-shape check is KEPT (it is what catches drift in
// this object); only the claim about what the true shape is has moved.
test('produces exactly the expected options shape, carrying the dedup identity', () => {
  const icon = { id: 'sparkle' };
  const options = buildTerminalOptions(panel({ name: 'x', cwd: '/work/x' }), icon);
  // `name` is deliberately absent: it is what pinned a static tab title and suppressed
  // Claude Code's OSC title (R5). `shellPath`/`shellArgs` carry the attach, so the
  // panel's process IS the attach — nothing is sent into a shell, and the descriptor's
  // `takeFocus` stays on the extension.ts side as a show() argument rather than
  // becoming a terminal option. This exact-shape assertion is what proves all of it.
  assert.deepStrictEqual(options, {
    cwd: '/work/x',
    shellPath: 'kc',
    shellArgs: ['session', 'attach', 'x'],
    iconPath: icon,
    isTransient: true,
    env: { KUBECODER_VSCODE_SESSION_NAME: 'x' },
  });
  // strictEnv is deliberately unset: setting it would make `env` replace the
  // inherited environment instead of layering over it, suppressing the window-id
  // that R1 injects via EnvironmentVariableCollection in exactly these terminals.
  assert.strictEqual('strictEnv' in options, false);
});

// CT-19 — the identity is read back off creationOptions, which returns the options
// as originally passed and is therefore immune to any later retitling. The fixture
// gives the terminal a name that does NOT match the session, which is the whole
// point: this is the state a panel is in once Claude's OSC title reaches the tab.
test('reads the session name back off a terminal whose title has changed', () => {
  const options = buildTerminalOptions(panel({ name: 'claude-2' }), { id: 'sparkle' });
  const live = terminal(options, '✳ Refactoring the planner…');
  assert.strictEqual(sessionNameOfTerminal(live), 'claude-2');
});

// The round trip, on its own: whatever the builder injects is what the read-back
// path recovers, for the name shapes the worker actually allocates.
test('round-trips every builder-injected session name through the reader', () => {
  for (const name of ['claude', 'claude-2', 'claude-10']) {
    const options = buildTerminalOptions(panel({ name }), { id: 'sparkle' });
    assert.ok(options.env);
    assert.strictEqual(options.env[SESSION_NAME_ENV_VAR], name);
    assert.strictEqual(sessionNameOfTerminal(terminal(options)), name);
  }
});

// CT-19 — a terminal this extension did not create is never a match. '' is the
// answer for every shape a foreign terminal can present, and because a panel
// descriptor's name is always non-empty, '' can never collide with a real session.
test('reports no session name for a terminal this extension did not create', () => {
  // The operator's own shell: created with no options at all.
  assert.strictEqual(sessionNameOfTerminal(terminal(undefined)), '');
  // Another extension's terminal: options, but no env block.
  assert.strictEqual(sessionNameOfTerminal(terminal({ name: 'bash', cwd: '/work' })), '');
  // An env block that does not carry our key.
  assert.strictEqual(sessionNameOfTerminal(terminal({ env: { PATH: '/usr/bin' } })), '');
  // A pty (ExtensionTerminalOptions) terminal: no env on the options type.
  assert.strictEqual(sessionNameOfTerminal(terminal({ pty: {} })), '');
  // Degenerate inputs never throw.
  assert.strictEqual(sessionNameOfTerminal(undefined), '');
  assert.strictEqual(sessionNameOfTerminal(asTerminal(null)), '');
  assert.strictEqual(sessionNameOfTerminal(asTerminal({})), '');
});

// A non-string value reads as absent rather than being coerced. Coercing would let a
// stray value stringify into something that matched a real session name and suppress
// a panel that should have opened.
test('treats a non-string injected value as absent', () => {
  assert.strictEqual(sessionNameOfTerminal(terminal({ env: { [SESSION_NAME_ENV_VAR]: 42 } })), '');
  assert.strictEqual(sessionNameOfTerminal(terminal({ env: { [SESSION_NAME_ENV_VAR]: null } })), '');
});

// The env var name is the extension's own and must not drift onto the worker's
// KUBECODER_SESSION_NAME, which the worker exports into the tmux session
// environment at launch and Claude expands into its MCP session-name header. Two
// writers on that name is a collision; the KUBECODER_VSCODE_ prefix is what keeps
// this key distinct from it and grouped with KUBECODER_VSCODE_WINDOW_ID.
test('injects under a name the worker does not already own', () => {
  assert.strictEqual(SESSION_NAME_ENV_VAR, 'KUBECODER_VSCODE_SESSION_NAME');
  assert.notStrictEqual(SESSION_NAME_ENV_VAR, 'KUBECODER_SESSION_NAME');
});

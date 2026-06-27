'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const { buildTerminalOptions } = require('../lib/terminal');

// A panel descriptor as produced by lib/plan.js (plain data, no vscode).
function panel(overrides) {
  return Object.assign(
    { name: 'claude', cwd: '/work/proj', command: 'exec worker session attach claude', takeFocus: true },
    overrides
  );
}

// TS-03-01 — the terminal is created opted out of VS Code persistence.
test('builds terminal options that opt out of VS Code persistence', () => {
  const options = buildTerminalOptions(panel(), { id: 'sparkle' });
  assert.strictEqual(options.isTransient, true);
});

// TS-03-02 — name, cwd, and the icon pass through unchanged.
test('passes name, cwd, and iconPath through unchanged', () => {
  const icon = { id: 'sparkle' };
  const options = buildTerminalOptions(
    panel({ name: 'claude-2', cwd: '/work/other' }),
    icon
  );
  assert.strictEqual(options.name, 'claude-2');
  assert.strictEqual(options.cwd, '/work/other');
  // The icon value is handed through by reference — it is constructed on the
  // extension.js side (the only module allowed to import `vscode`).
  assert.strictEqual(options.iconPath, icon);
});

// TS-03-03 — the full options shape, including the persistence opt-out, and no
// injected environment (no `env` block, EX-10 / no-injected-env rule).
test('produces exactly the expected options shape with no injected env', () => {
  const icon = { id: 'sparkle' };
  const options = buildTerminalOptions(panel({ name: 'x', cwd: '/work/x' }), icon);
  // `command` is deliberately NOT a terminal option — it is delivered via
  // terminal.sendText(panel.command) in extension.js, so the helper intentionally
  // omits it; this exact-shape assertion proves it is absent.
  assert.deepStrictEqual(options, {
    name: 'x',
    cwd: '/work/x',
    iconPath: icon,
    isTransient: true,
  });
  assert.strictEqual('env' in options, false);
});

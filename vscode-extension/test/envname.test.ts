import { test } from 'node:test';
import * as assert from 'node:assert';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { readEnvName, ENV_NAME_DIR, ENV_NAME_FILE } from '../lib/envname';

function tempDir(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-envname-'));
}

// Write the name the way the worker does — tmp-then-rename with a trailing newline
// (worker/internal/envname/envname.go:31-36) — so the read is exercised against the file
// the writer actually leaves behind.
function writeEnvName(dir: string, name: string): void {
  const target = path.join(dir, ENV_NAME_FILE);
  const tmp = target + '.tmp';
  fs.writeFileSync(tmp, name + '\n');
  fs.renameSync(tmp, target);
}

// Capture console.warn so a deliberate failure path does not pollute the test output, and
// so the "did it log the cause" half of quiet-failure logging is assertable.
function captureWarn(fn: () => void): string[] {
  const lines: string[] = [];
  const original = console.warn;
  console.warn = (line: unknown): void => {
    lines.push(String(line));
  };
  try {
    fn();
  } finally {
    console.warn = original;
  }
  return lines;
}

// TS-07-01 — an absent file is the normal "name is unset" state (envname.go `Read`
// returns present=false on IsNotExist) and must be silent: it is the state every
// unnamed environment is in, so warning would log on every read.
test('readEnvName returns empty and stays silent when the file is absent', () => {
  const dir = tempDir();
  try {
    const warnings = captureWarn(() => {
      assert.strictEqual(readEnvName(dir), '');
    });
    assert.deepStrictEqual(warnings, []);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// TS-07-02 — the writer appends a trailing newline; exactly one is trimmed, mirroring the
// Go reader's TrimSuffix (envname.go:60).
test('readEnvName trims the trailing newline', () => {
  const dir = tempDir();
  try {
    writeEnvName(dir, 'IoTSupport-Env-1');
    assert.strictEqual(readEnvName(dir), 'IoTSupport-Env-1');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// TS-07-03 — the name is whatever the operator passed to `kc env rename`, so spaces and
// brackets are content, not syntax: they survive the read verbatim. A second trailing
// newline is content too — only one is trimmed.
test('readEnvName returns a name with spaces and brackets verbatim', () => {
  const dir = tempDir();
  try {
    writeEnvName(dir, 'My Env [staging]');
    assert.strictEqual(readEnvName(dir), 'My Env [staging]');

    fs.writeFileSync(path.join(dir, ENV_NAME_FILE), 'trailing\n\n');
    assert.strictEqual(readEnvName(dir), 'trailing\n');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// TS-07-04 — an absent directory degrades exactly like an absent file. On a live pod the
// directory is an emptyDir mount and always exists, so this is the "not created yet"
// degradation, and it must not throw at activation (EX-08).
test('readEnvName returns empty when the directory is absent', () => {
  const dir = tempDir();
  fs.rmSync(dir, { recursive: true, force: true });
  const warnings = captureWarn(() => {
    assert.strictEqual(readEnvName(dir), '');
  });
  assert.deepStrictEqual(warnings, []);
});

// TS-07-05 — a read failure that is NOT "absent" degrades the same way but logs its cause
// once, per the subproject's quiet-failure logging rule. EISDIR is used because it is
// deterministic and needs no permission games.
test('readEnvName logs the cause and degrades on an unreadable path', () => {
  const dir = tempDir();
  try {
    fs.mkdirSync(path.join(dir, ENV_NAME_FILE));
    const warnings = captureWarn(() => {
      assert.strictEqual(readEnvName(dir), '');
    });
    assert.strictEqual(warnings.length, 1);
    assert.match(warnings[0], /env-name read failed/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// TS-07-10 — the directory and filename are the single literals the whole module agrees
// on, and they must match the worker's own DefaultPath (`/run/kubecoder/env-name`,
// envname.go:22). A drift here is silent: the seed would simply never find a name.
test('the seeded path matches the worker DefaultPath', () => {
  assert.strictEqual(ENV_NAME_DIR + '/' + ENV_NAME_FILE, '/run/kubecoder/env-name');
});

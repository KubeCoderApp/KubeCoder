'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {
  readEnvName,
  watchEnvName,
  isEnvNameEvent,
  ENV_NAME_DIR,
  ENV_NAME_FILE,
} = require('../lib/envname');

function tempDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-envname-'));
}

// Write the name the way the worker does — tmp-then-rename with a trailing newline
// (worker/internal/envname/envname.go:31-36) — so the tests exercise the real event
// sequence, `.tmp` events included, rather than a simplified single write.
function writeEnvName(dir, name) {
  const target = path.join(dir, ENV_NAME_FILE);
  const tmp = target + '.tmp';
  fs.writeFileSync(tmp, name + '\n');
  fs.renameSync(tmp, target);
}

// Capture console.warn so a deliberate failure path does not pollute the test output, and
// so the "did it log the cause" half of quiet-failure logging is assertable.
function captureWarn(fn) {
  const lines = [];
  const original = console.warn;
  console.warn = (line) => lines.push(String(line));
  try {
    fn();
  } finally {
    console.warn = original;
  }
  return lines;
}

function waitFor(predicate, timeoutMs) {
  return new Promise((resolve, reject) => {
    const deadline = Date.now() + timeoutMs;
    const tick = () => {
      if (predicate()) {
        resolve();
        return;
      }
      if (Date.now() > deadline) {
        reject(new Error('timed out waiting for the watch callback'));
        return;
      }
      setTimeout(tick, 10);
    };
    tick();
  });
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

// TS-07-06 — the `.tmp` filter. The write is tmp-then-rename, so the directory watch sees
// `env-name.tmp` events too; reacting to them would re-render the title off a file the
// atomic write exists to hide. A null filename means the platform could not say which
// entry changed, so the safe answer is to re-read.
test('isEnvNameEvent accepts the name file and rejects its tmp sibling', () => {
  assert.strictEqual(isEnvNameEvent(ENV_NAME_FILE), true);
  assert.strictEqual(isEnvNameEvent('env-name.tmp'), false);
  assert.strictEqual(isEnvNameEvent('something-else'), false);
  assert.strictEqual(isEnvNameEvent(''), false);
  assert.strictEqual(isEnvNameEvent(null), true);
  assert.strictEqual(isEnvNameEvent(undefined), true);
});

// TS-07-07 — end to end: a real tmp-then-rename write fires onChange, and a re-read from
// inside the callback sees the new name. This is the mechanism the live-rename tracking
// rests on (CT-15) — the callback is what re-sets the context key.
test('watchEnvName fires on a rename and the re-read sees the new name', async () => {
  const dir = tempDir();
  const seen = [];
  const watcher = watchEnvName(dir, () => {
    seen.push(readEnvName(dir));
  });
  try {
    writeEnvName(dir, 'renamed-once');
    await waitFor(() => seen.includes('renamed-once'), 4000);

    writeEnvName(dir, 'renamed-twice');
    await waitFor(() => seen.includes('renamed-twice'), 4000);
  } finally {
    watcher.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// TS-07-08 — clearing the name fires too. A clear is `kc env rename` with no name, which
// removes the file (envname.go `Remove`), and the title must fall back to the workspace
// label rather than freezing on the old name.
test('watchEnvName fires when the name is cleared', async () => {
  const dir = tempDir();
  writeEnvName(dir, 'about-to-be-cleared');
  const seen = [];
  const watcher = watchEnvName(dir, () => {
    seen.push(readEnvName(dir));
  });
  try {
    fs.rmSync(path.join(dir, ENV_NAME_FILE));
    await waitFor(() => seen.includes(''), 4000);
  } finally {
    watcher.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// TS-07-09 — a watch that cannot be established logs and returns a closeable no-op rather
// than throwing: activation must survive it (EX-08), losing only live tracking.
test('watchEnvName degrades to a closeable no-op when the directory is absent', () => {
  const dir = tempDir();
  fs.rmSync(dir, { recursive: true, force: true });

  let watcher;
  const warnings = captureWarn(() => {
    watcher = watchEnvName(dir, () => {
      assert.fail('a failed watch must never call onChange');
    });
  });

  assert.strictEqual(warnings.length, 1);
  assert.match(warnings[0], /env-name watch failed/);
  // Idempotent close: the disposable is pushed into context.subscriptions, and the host
  // may dispose it after deactivate has already run.
  watcher.close();
  watcher.close();
});

// TS-07-10 — the directory and filename are the single literals the whole module agrees
// on, and they must match the worker's own DefaultPath (`/run/kubecoder/env-name`,
// envname.go:22). A drift here is silent: the title would simply never find a name.
test('the watched path matches the worker DefaultPath', () => {
  assert.strictEqual(ENV_NAME_DIR + '/' + ENV_NAME_FILE, '/run/kubecoder/env-name');
});

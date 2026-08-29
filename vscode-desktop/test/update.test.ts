import { test } from 'node:test';
import * as assert from 'node:assert';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as http from 'node:http';
import type { AddressInfo } from 'node:net';
import {
  SelfUpdate,
  VSIX_FILE_NAME,
  downloadVsix,
  isNewerVersion,
  parseUpdateManifest,
  readUpdateManifest,
  reloadFailureMessage,
  resolveVsixUrl,
  updateFailureMessage,
} from '../lib/update';
import type { SelfUpdateOptions } from '../lib/update';

// The published files, served the way the manual sidecar serves them: static bytes under one
// prefix, no authentication and no redirect. A test rewrites `answers` to script a sequence and
// reads `requests` back to say what the window actually fetched.
interface FakeSite {
  origin: string;
  requests: string[];
  answers: Map<string, { status: number; body: string }>;
  close(): Promise<void>;
}

function startSite(answers: Record<string, { status: number; body: string }>): Promise<FakeSite> {
  const requests: string[] = [];
  const table = new Map(Object.entries(answers));
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const url = req.url || '';
      requests.push(url);
      const answer = table.get(url);
      if (answer === undefined) {
        res.writeHead(404);
        res.end('not found');
        return;
      }
      res.writeHead(answer.status);
      res.end(answer.body);
    });
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address() as AddressInfo;
      resolve({
        origin: 'http://127.0.0.1:' + port,
        requests,
        answers: table,
        close: () =>
          new Promise((done) => {
            server.closeAllConnections();
            server.close(() => done());
          }),
      });
    });
  });
}

// Polls until the predicate holds. The loop's own steps are driven by real round-trips to the
// site above, so nothing here can await a promise the machine did not hand back.
function until(predicate: () => boolean, description: string): Promise<void> {
  const deadline = Date.now() + 2000;
  return new Promise((resolve, reject) => {
    function poll(): void {
      if (predicate()) {
        resolve();
        return;
      }
      if (Date.now() > deadline) {
        reject(new Error('timed out waiting for ' + description));
        return;
      }
      setTimeout(poll, 5);
    }
    poll();
  });
}

function storage(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-desktop-update-'));
}

// One run of the machine, and everything it asked the window for. Nothing here touches a clock:
// the gap between checks is injected, so the loop's shape is asserted rather than raced.
interface Run {
  update: SelfUpdate;
  confirmed: string[];
  installed: string[];
  reloads: string[];
  reports: string[];
  sleeps: number[];
  storageDir: string;
}

function machine(
  site: FakeSite,
  options: Partial<SelfUpdateOptions> & { consent?: boolean[]; manifestPath?: string } = {}
): Run {
  const storageDir = options.storageDir || storage();
  const consent = options.consent === undefined ? [] : [...options.consent];
  const run: Run = {
    update: undefined as unknown as SelfUpdate,
    confirmed: [],
    installed: [],
    reloads: [],
    reports: [],
    sleeps: [],
    storageDir,
  };
  run.update = new SelfUpdate({
    manifestUrl: options.manifestUrl
      ? options.manifestUrl
      : () => site.origin + (options.manifestPath || '/desktop/latest.json'),
    installedVersion: options.installedVersion || '0.0.7',
    storageDir,
    confirm: options.confirm
      ? options.confirm
      : (version) => {
          run.confirmed.push(version);
          const answer = consent.shift();
          return Promise.resolve(answer === undefined ? true : answer);
        },
    install: options.install
      ? options.install
      : (filePath) => {
          run.installed.push(filePath);
          return Promise.resolve();
        },
    offerReload: options.offerReload
      ? options.offerReload
      : (version) => {
          run.reloads.push(version);
          return Promise.resolve();
        },
    report: (message) => {
      run.reports.push(message);
    },
    sleep: (delayMs) => {
      run.sleeps.push(delayMs);
      return Promise.resolve();
    },
    intervalMs: options.intervalMs,
  });
  return run;
}

const MANIFEST = { status: 200, body: JSON.stringify({ version: '0.0.9', url: 'x.vsix' }) };
const VSIX = { status: 200, body: 'PK-the-packaged-extension' };
const SITE = { '/desktop/latest.json': MANIFEST, '/desktop/x.vsix': VSIX };

// The dotted numeric form vsce accepts and the packaging script stamps. Ordering is
// component-wise, so a build number that rolled past ten is newer rather than lexically smaller.
test('a published version is newer only when it orders above the running one', () => {
  assert.strictEqual(isNewerVersion('0.0.9', '0.0.8'), true);
  assert.strictEqual(isNewerVersion('0.0.42', '0.0.9'), true);
  assert.strictEqual(isNewerVersion('0.1.0', '0.0.99'), true);
  assert.strictEqual(isNewerVersion('1.0', '0.9.9'), true);

  assert.strictEqual(isNewerVersion('0.0.8', '0.0.8'), false);
  assert.strictEqual(isNewerVersion('0.0.7', '0.0.8'), false);
  assert.strictEqual(isNewerVersion('0.0.8', '0.0.8.1'), false);
});

// A pair this cannot order is not an update: a check that cannot tell does nothing rather than
// installing something over a version it did not understand.
test('an unorderable version is not an update', () => {
  assert.strictEqual(isNewerVersion('0.0.9-rc.1', '0.0.8'), false);
  assert.strictEqual(isNewerVersion('0.0.9', ''), false);
  assert.strictEqual(isNewerVersion('latest', '0.0.8'), false);
});

test('a manifest is what carries both members as non-empty strings', () => {
  assert.deepStrictEqual(parseUpdateManifest('{"version":"0.0.9","url":"a.vsix"}'), {
    version: '0.0.9',
    url: 'a.vsix',
  });

  assert.strictEqual(parseUpdateManifest('not json'), undefined);
  assert.strictEqual(parseUpdateManifest('["0.0.9"]'), undefined);
  assert.strictEqual(parseUpdateManifest('{"url":"a.vsix"}'), undefined);
  assert.strictEqual(parseUpdateManifest('{"version":"0.0.9"}'), undefined);
  assert.strictEqual(parseUpdateManifest('{"version":"","url":"a.vsix"}'), undefined);
  assert.strictEqual(parseUpdateManifest('{"version":"0.0.9","url":""}'), undefined);
});

// P13's rule: `url` is resolved against the manifest's OWN url, so the served directory carries no
// copy of its public prefix and moves by changing the ingress location alone.
test('the vsix url is resolved against the manifest it came from', () => {
  assert.strictEqual(
    resolveVsixUrl('https://kubecoder.home/desktop/latest.json', 'kubecoder-desktop.vsix'),
    'https://kubecoder.home/desktop/kubecoder-desktop.vsix'
  );
  assert.strictEqual(
    resolveVsixUrl('https://kubecoder.home/somewhere/else/latest.json', 'kubecoder-desktop.vsix'),
    'https://kubecoder.home/somewhere/else/kubecoder-desktop.vsix'
  );
  assert.strictEqual(resolveVsixUrl('not a url', 'kubecoder-desktop.vsix'), undefined);
});

test('the manifest is read off the published url', async () => {
  const site = await startSite(SITE);
  try {
    const read = await readUpdateManifest(site.origin + '/desktop/latest.json');

    assert.deepStrictEqual(read, { outcome: 'ok', body: { version: '0.0.9', url: 'x.vsix' } });
  } finally {
    await site.close();
  }
});

test('a manifest that is missing, unreadable or not a manifest is a named failure', async () => {
  const site = await startSite({
    '/desktop/garbage.json': { status: 200, body: '<html>captive portal</html>' },
  });
  try {
    const missing = await readUpdateManifest(site.origin + '/desktop/latest.json');
    const garbage = await readUpdateManifest(site.origin + '/desktop/garbage.json');
    await site.close();
    // Nothing listening: the laptop is off the home network.
    const unreachable = await readUpdateManifest(site.origin + '/desktop/latest.json', 500);

    assert.strictEqual(missing.outcome, 'failed');
    assert.match(missing.outcome === 'failed' ? missing.reason : '', /404/);
    assert.strictEqual(garbage.outcome, 'failed');
    assert.strictEqual(unreachable.outcome, 'failed');
  } finally {
    await site.close();
  }
});

// The scheme check is the parse boundary on a setting an operator typed: a `file:` URL would
// otherwise reach Node's http module and throw where nothing catches it.
test('a url this cannot fetch over is a named failure and no request', async () => {
  const read = await readUpdateManifest('file:///etc/passwd');

  assert.strictEqual(read.outcome, 'failed');
});

test('the vsix is written into the directory it is given', async () => {
  const site = await startSite(SITE);
  const dir = storage();
  try {
    const file = path.join(dir, 'nested', VSIX_FILE_NAME);
    const downloaded = await downloadVsix(site.origin + '/desktop/x.vsix', file);

    assert.deepStrictEqual(downloaded, { outcome: 'ok', body: file });
    assert.strictEqual(fs.readFileSync(file, 'utf8'), VSIX.body);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
    await site.close();
  }
});

test('a vsix that is not served leaves no file behind', async () => {
  const site = await startSite({});
  const dir = storage();
  try {
    const file = path.join(dir, VSIX_FILE_NAME);
    const downloaded = await downloadVsix(site.origin + '/desktop/x.vsix', file);

    assert.strictEqual(downloaded.outcome, 'failed');
    assert.strictEqual(fs.existsSync(file), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
    await site.close();
  }
});

test('a published version newer than this one is offered, downloaded, installed and reloaded', async () => {
  const site = await startSite(SITE);
  const run = machine(site);
  try {
    await run.update.check();

    assert.deepStrictEqual(run.confirmed, ['0.0.9']);
    assert.deepStrictEqual(run.installed, [path.join(run.storageDir, VSIX_FILE_NAME)]);
    assert.strictEqual(fs.readFileSync(run.installed[0], 'utf8'), VSIX.body);
    assert.deepStrictEqual(run.reloads, ['0.0.9']);
    assert.deepStrictEqual(run.reports, []);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// Installing a VSIX does not change the version the RUNNING extension reports, so a second check
// meets the same manifest it just acted on. Without the memory it would download and install the
// same file again — and put the reload prompt up a second time.
test('a second check does not re-download what this window already installed', async () => {
  const site = await startSite(SITE);
  const run = machine(site);
  try {
    await run.update.check();
    const downloads = site.requests.filter((url) => url === '/desktop/x.vsix').length;
    await run.update.check();

    assert.strictEqual(downloads, 1);
    assert.strictEqual(site.requests.filter((url) => url === '/desktop/x.vsix').length, 1);
    assert.deepStrictEqual(run.confirmed, ['0.0.9']);
    assert.deepStrictEqual(run.reloads, ['0.0.9']);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// A newer one still gets through: the memory is the version acted on, not a flag that turns the
// updater off for the window's lifetime.
test('a version newer than the one already installed is offered again', async () => {
  const site = await startSite(SITE);
  const run = machine(site);
  try {
    await run.update.check();
    site.answers.set('/desktop/latest.json', {
      status: 200,
      body: JSON.stringify({ version: '0.0.11', url: 'x.vsix' }),
    });
    await run.update.check();

    assert.deepStrictEqual(run.confirmed, ['0.0.9', '0.0.11']);
    assert.deepStrictEqual(run.reloads, ['0.0.9', '0.0.11']);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

test('a declined update downloads nothing and is not put up again for the same version', async () => {
  const site = await startSite(SITE);
  const run = machine(site, { consent: [false] });
  try {
    await run.update.check();
    await run.update.check();

    assert.deepStrictEqual(run.confirmed, ['0.0.9']);
    assert.deepStrictEqual(run.installed, []);
    assert.deepStrictEqual(site.requests.filter((url) => url === '/desktop/x.vsix'), []);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

test('a published version this window is already running is not offered at all', async () => {
  const site = await startSite(SITE);
  const run = machine(site, { installedVersion: '0.0.9' });
  try {
    await run.update.check();

    assert.deepStrictEqual(run.confirmed, []);
    assert.deepStrictEqual(run.installed, []);
    assert.deepStrictEqual(site.requests, ['/desktop/latest.json']);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// R37's quiet half: a laptop off the home network reaches nothing, and that is not something to
// interrupt the operator about.
test('a check that fails reports nothing and asks nothing', async () => {
  const site = await startSite({});
  const run = machine(site);
  try {
    await run.update.check();

    assert.deepStrictEqual(run.reports, []);
    assert.deepStrictEqual(run.confirmed, []);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// The setting is what turns the check off: an empty one fetches nothing rather than falling back
// to a URL of the extension's own.
test('a blank manifest setting fetches nothing', async () => {
  const site = await startSite(SITE);
  const blank = machine(site, { manifestUrl: () => '   ' });
  const unset = machine(site, { manifestUrl: () => undefined });
  try {
    await blank.update.check();
    await unset.update.check();

    assert.deepStrictEqual(site.requests, []);
  } finally {
    fs.rmSync(blank.storageDir, { recursive: true, force: true });
    fs.rmSync(unset.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// Past the consent the operator is owed the answer: they pressed the button.
test('a download that fails after the consent says so', async () => {
  const site = await startSite({ '/desktop/latest.json': MANIFEST });
  const run = machine(site);
  try {
    await run.update.check();

    assert.deepStrictEqual(run.confirmed, ['0.0.9']);
    assert.strictEqual(run.reports.length, 1);
    assert.match(run.reports[0], /0\.0\.9/);
    assert.deepStrictEqual(run.installed, []);
    assert.deepStrictEqual(run.reloads, []);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

test('an install the host refuses says so, and the next check tries again', async () => {
  const site = await startSite(SITE);
  const run = machine(site, {
    install: () => Promise.reject(new Error('extension host said no')),
  });
  try {
    await run.update.check();
    await run.update.check();

    assert.deepStrictEqual(run.reports, [
      updateFailureMessage('0.0.9', 'extension host said no'),
      updateFailureMessage('0.0.9', 'extension host said no'),
    ]);
    assert.deepStrictEqual(run.reloads, []);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// The loop: a check as the window comes up, then one per gap, and a dispose that ends it where it
// stands rather than at the end of a gap it is sitting out.
test('the window checks on activation and once per gap, until it is disposed', async () => {
  const site = await startSite({ '/desktop/latest.json': MANIFEST });
  const run = machine(site, { installedVersion: '0.0.9', intervalMs: 4242 });
  try {
    run.update.start();
    // Three checks: the activation one and two gaps. The gap is injected and resolves at once, so
    // the loop is stepped by its own round-trips rather than by a clock.
    await until(() => site.requests.length >= 3, 'the loop to check three times');
    run.update.dispose();
    const checks = site.requests.length;
    await until(() => run.sleeps.length >= 2, 'the two gaps it waited out');

    assert.ok(checks >= 3, 'the loop checked ' + checks + ' times');
    assert.strictEqual(site.requests.length, checks, 'the loop went on after dispose()');
    assert.deepStrictEqual(run.sleeps.slice(0, 2), [4242, 4242]);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// The three moves that are not HTTP results — the write onto disk and the two host prompts — can
// throw, and a throw out of check() would take the loop with it: the window would stop checking
// for the rest of its life, having told nobody.
test('a write the filesystem refuses says so, and the next check tries again', async () => {
  const site = await startSite(SITE);
  // A storage directory that cannot be created: its parent is a regular file, so mkdir fails
  // ENOTDIR — the same shape as the EROFS, ENOSPC or EPERM a full disk or a virus scanner
  // holding the file produces on a multi-megabyte write.
  const root = storage();
  fs.writeFileSync(path.join(root, 'blocker'), 'not a directory');
  const run = machine(site, { storageDir: path.join(root, 'blocker', 'globalStorage') });
  try {
    await run.update.check();
    await run.update.check();

    assert.deepStrictEqual(run.confirmed, ['0.0.9', '0.0.9']);
    assert.strictEqual(run.reports.length, 2, 'both failures reported');
    assert.match(run.reports[0], /0\.0\.9/);
    assert.match(run.reports[0], /ENOTDIR/);
    assert.deepStrictEqual(run.installed, []);
    assert.deepStrictEqual(run.reloads, []);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
    await site.close();
  }
});

// Before the consent nobody has been asked for anything, so a prompt that fails is a failed check
// and stays quiet (plan: "A failed check reaches nobody"). What it may not do is end the loop.
test('a consent prompt that fails is a quiet check and the window goes on checking', async () => {
  const site = await startSite(SITE);
  const run = machine(site, {
    confirm: () => Promise.reject(new Error('no window to prompt in')),
    intervalMs: 4242,
  });
  try {
    await run.update.check();
    run.update.start();
    await until(() => site.requests.length >= 3, 'the loop to check again after the throw');
    run.update.dispose();

    assert.deepStrictEqual(run.reports, [], 'a failed check reaches nobody');
    assert.deepStrictEqual(run.installed, []);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// Past the consent, and the install landed: the version IS on disk, so this is not "could not
// install" and the next check must not put it up again — only the reload went unasked.
test('a reload prompt that fails says so, and the installed version is not offered again', async () => {
  const site = await startSite(SITE);
  const run = machine(site, {
    offerReload: () => Promise.reject(new Error('the window would not prompt')),
  });
  try {
    await run.update.check();
    await run.update.check();

    assert.strictEqual(run.installed.length, 1, 'installed once');
    assert.deepStrictEqual(run.reports, [
      reloadFailureMessage('0.0.9', 'the window would not prompt'),
    ]);
    assert.notStrictEqual(
      reloadFailureMessage('0.0.9', 'the window would not prompt'),
      updateFailureMessage('0.0.9', 'the window would not prompt'),
      'what a failed reload says is not what a failed install says'
    );
    assert.deepStrictEqual(run.confirmed, ['0.0.9'], 'the installed version is not offered again');
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

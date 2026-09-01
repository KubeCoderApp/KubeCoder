import { test } from 'node:test';
import * as assert from 'node:assert';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as http from 'node:http';
import type { AddressInfo } from 'node:net';
import {
  SelfUpdate,
  downloadVsix,
  isNewerVersion,
  parseUpdateManifest,
  pruneVsixFiles,
  readUpdateManifest,
  resolveVsixUrl,
  vsixFileName,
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
// the gap between checks is injected, so the loop's shape is asserted rather than raced. There is
// no consent hook to script and no report hook to read back — the window is asked nothing and told
// nothing, so what a test can observe is what was installed and what reload was offered.
interface Run {
  update: SelfUpdate;
  installed: string[];
  reloads: string[];
  sleeps: number[];
  storageDir: string;
}

function machine(
  site: FakeSite,
  options: Partial<SelfUpdateOptions> & { manifestPath?: string } = {}
): Run {
  const storageDir = options.storageDir || storage();
  const run: Run = {
    update: undefined as unknown as SelfUpdate,
    installed: [],
    reloads: [],
    sleeps: [],
    storageDir,
  };
  run.update = new SelfUpdate({
    manifestUrl: options.manifestUrl
      ? options.manifestUrl
      : () => site.origin + (options.manifestPath || '/desktop/latest.json'),
    installedVersion: options.installedVersion || '0.0.7',
    storageDir,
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
  // The published version names the file the VSIX is written as, so this is also what keeps a
  // manifest from steering that write out of the storage directory.
  assert.strictEqual(isNewerVersion('../../0.0.9', '0.0.8'), false);
});

// One file per version, under a name the prune pattern matches — including the fixed name earlier
// builds wrote, which is why it is swept rather than migrated.
test('the vsix is named for the version it holds', () => {
  assert.strictEqual(vsixFileName('0.0.9'), 'kubecoder-desktop-0.0.9.vsix');
  assert.notStrictEqual(vsixFileName('0.0.9'), vsixFileName('0.0.11'));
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

test('the vsix is written into the directory it is given, and nothing else is', async () => {
  const site = await startSite(SITE);
  const dir = storage();
  try {
    const file = path.join(dir, 'nested', vsixFileName('0.0.9'));
    const downloaded = await downloadVsix(site.origin + '/desktop/x.vsix', file);

    assert.deepStrictEqual(downloaded, { outcome: 'ok', body: file });
    assert.strictEqual(fs.readFileSync(file, 'utf8'), VSIX.body);
    // The temporary the bytes were renamed from does not stay behind.
    assert.deepStrictEqual(fs.readdirSync(path.dirname(file)), [path.basename(file)]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
    await site.close();
  }
});

test('a vsix that is not served leaves no file behind', async () => {
  const site = await startSite({});
  const dir = storage();
  try {
    const file = path.join(dir, vsixFileName('0.0.9'));
    const downloaded = await downloadVsix(site.origin + '/desktop/x.vsix', file);

    assert.strictEqual(downloaded.outcome, 'failed');
    assert.strictEqual(fs.existsSync(file), false);
    assert.deepStrictEqual(fs.readdirSync(dir), []);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
    await site.close();
  }
});

// B12, at the level the guarantee lives: the storage directory is shared by every window of the
// installation, and the file the install command is pointed at is replaced in one step. Downloads
// running at the same time never expose a prefix of either version at that path.
test('concurrent downloads never leave a partial file where the install command looks', async () => {
  const big = 'PK' + 'the packaged desktop extension, '.repeat(64 * 1024);
  const site = await startSite({ '/desktop/x.vsix': { status: 200, body: big } });
  const dir = storage();
  const file = path.join(dir, vsixFileName('0.0.9'));
  const earlier = 'PK an earlier version';
  fs.writeFileSync(file, earlier);
  const sizes: number[] = [];
  const sampler = setInterval(() => {
    sizes.push(fs.existsSync(file) ? fs.statSync(file).size : -1);
  }, 1);
  try {
    const downloaded = await Promise.all(
      [1, 2, 3, 4].map(() => downloadVsix(site.origin + '/desktop/x.vsix', file))
    );
    clearInterval(sampler);

    assert.deepStrictEqual(
      downloaded.map((one) => one.outcome),
      ['ok', 'ok', 'ok', 'ok']
    );
    assert.strictEqual(fs.readFileSync(file, 'utf8'), big);
    assert.ok(sizes.length > 0, 'the file was never sampled');
    assert.deepStrictEqual(
      sizes.filter((size) => size !== earlier.length && size !== big.length),
      [],
      'the path held something that was neither whole version'
    );
    // Four downloads, four temporaries, none of them left behind.
    assert.deepStrictEqual(fs.readdirSync(dir), [path.basename(file)]);
  } finally {
    clearInterval(sampler);
    fs.rmSync(dir, { recursive: true, force: true });
    await site.close();
  }
});

// The directory holds one VSIX rather than one per version — the fixed name earlier builds wrote
// included, which is swept rather than migrated. What is not this extension's is left alone.
test('a landed vsix prunes the ones the directory already held', async () => {
  const dir = storage();
  try {
    fs.writeFileSync(path.join(dir, vsixFileName('0.0.9')), 'the new one');
    fs.writeFileSync(path.join(dir, vsixFileName('0.0.8')), 'an older one');
    fs.writeFileSync(path.join(dir, 'kubecoder-desktop.vsix'), 'the fixed name');
    fs.writeFileSync(path.join(dir, 'something-else.json'), 'not ours');

    await pruneVsixFiles(dir, vsixFileName('0.0.9'));

    assert.deepStrictEqual(fs.readdirSync(dir).sort(), [
      vsixFileName('0.0.9'),
      'something-else.json',
    ]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// A directory nothing has written to yet is not a failure: the first check creates it.
test('pruning a directory that does not exist does nothing', async () => {
  const dir = storage();
  try {
    await pruneVsixFiles(path.join(dir, 'never-written'), vsixFileName('0.0.9'));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// The whole of what a check does now: nothing is put to the operator before the install, because
// there is no consent hook left to put it to.
test('a published version newer than this one is downloaded and installed without asking', async () => {
  const site = await startSite(SITE);
  const run = machine(site);
  try {
    await run.update.check();

    assert.deepStrictEqual(run.installed, [path.join(run.storageDir, vsixFileName('0.0.9'))]);
    assert.strictEqual(fs.readFileSync(run.installed[0], 'utf8'), VSIX.body);
    assert.deepStrictEqual(run.reloads, ['0.0.9']);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// Every window of the installation downloads into one directory, and none of them waits on
// another: both install a whole VSIX, both offer their own reload, and the directory holds one
// file when they are done.
test('two windows sharing the storage directory each install a whole vsix', async () => {
  const site = await startSite(SITE);
  const storageDir = storage();
  const contents: string[] = [];
  const read = (filePath: string): Promise<void> => {
    contents.push(fs.readFileSync(filePath, 'utf8'));
    return Promise.resolve();
  };
  const one = machine(site, { storageDir, install: read });
  const two = machine(site, { storageDir, install: read });
  try {
    await Promise.all([one.update.check(), two.update.check()]);

    assert.deepStrictEqual(contents, [VSIX.body, VSIX.body]);
    assert.deepStrictEqual(one.reloads, ['0.0.9']);
    assert.deepStrictEqual(two.reloads, ['0.0.9']);
    assert.deepStrictEqual(fs.readdirSync(storageDir), [vsixFileName('0.0.9')]);
  } finally {
    fs.rmSync(storageDir, { recursive: true, force: true });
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
    assert.deepStrictEqual(run.installed.length, 1);
    assert.deepStrictEqual(run.reloads, ['0.0.9']);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// A newer one still gets through: the memory is the version acted on, not a flag that turns the
// updater off for the window's lifetime. The one it replaces goes with it, so a window that
// updates all week leaves one file rather than one per version.
test('a version newer than the one already installed is installed over it', async () => {
  const site = await startSite(SITE);
  const run = machine(site);
  try {
    await run.update.check();
    site.answers.set('/desktop/latest.json', {
      status: 200,
      body: JSON.stringify({ version: '0.0.11', url: 'x.vsix' }),
    });
    await run.update.check();

    assert.deepStrictEqual(run.installed, [
      path.join(run.storageDir, vsixFileName('0.0.9')),
      path.join(run.storageDir, vsixFileName('0.0.11')),
    ]);
    assert.deepStrictEqual(run.reloads, ['0.0.9', '0.0.11']);
    assert.deepStrictEqual(fs.readdirSync(run.storageDir), [vsixFileName('0.0.11')]);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

test('a published version this window is already running is not downloaded at all', async () => {
  const site = await startSite(SITE);
  const run = machine(site, { installedVersion: '0.0.9' });
  try {
    await run.update.check();

    assert.deepStrictEqual(run.installed, []);
    assert.deepStrictEqual(run.reloads, []);
    assert.deepStrictEqual(site.requests, ['/desktop/latest.json']);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// The quiet half, which is now the whole of it: a laptop off the home network reaches nothing, and
// that is not something to interrupt the operator about.
test('a check that fails installs nothing and says nothing', async () => {
  const site = await startSite({});
  const run = machine(site);
  try {
    await run.update.check();

    assert.deepStrictEqual(run.installed, []);
    assert.deepStrictEqual(run.reloads, []);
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

// The manifest is served and the VSIX is not: nobody pressed anything, so this is as quiet as a
// failed check, and it leaves the directory as it found it.
test('a download that fails is quiet and leaves no file behind', async () => {
  const site = await startSite({ '/desktop/latest.json': MANIFEST });
  const run = machine(site);
  try {
    await run.update.check();

    assert.deepStrictEqual(run.installed, []);
    assert.deepStrictEqual(run.reloads, []);
    assert.deepStrictEqual(fs.readdirSync(run.storageDir), []);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// A failed install is not recorded, so the version is not held back: the next check installs it
// again rather than the window sitting on a failure nobody was told about.
test('an install the host refuses is quiet, and the next check tries again', async () => {
  const site = await startSite(SITE);
  const refused: string[] = [];
  const run = machine(site, {
    install: (filePath) => {
      refused.push(filePath);
      return Promise.reject(new Error('extension host said no'));
    },
  });
  try {
    await run.update.check();
    await run.update.check();

    assert.deepStrictEqual(refused, [
      path.join(run.storageDir, vsixFileName('0.0.9')),
      path.join(run.storageDir, vsixFileName('0.0.9')),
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
test('a write the filesystem refuses is quiet, and the next check tries again', async () => {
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

    assert.strictEqual(
      site.requests.filter((url) => url === '/desktop/x.vsix').length,
      2,
      'the second check did not try again'
    );
    assert.deepStrictEqual(run.installed, []);
    assert.deepStrictEqual(run.reloads, []);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
    await site.close();
  }
});

// The two host moves can throw, and a throw out of check() would take the loop with it: the window
// would stop checking for the rest of its life, having told nobody.
test('an install that throws does not end the loop the window checks on', async () => {
  const site = await startSite(SITE);
  const run = machine(site, {
    install: () => Promise.reject(new Error('no extension host to install into')),
    intervalMs: 4242,
  });
  try {
    await run.update.check();
    run.update.start();
    await until(() => site.requests.length >= 4, 'the loop to check again after the throw');
    run.update.dispose();

    assert.deepStrictEqual(run.reloads, []);
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

// The install landed: the version IS on disk and the next window start runs it, so the next check
// must not install it again — only the reload went unoffered, and that is as quiet as the rest.
test('a reload prompt that fails installs nothing again and does not end the loop', async () => {
  const site = await startSite(SITE);
  const run = machine(site, {
    offerReload: () => Promise.reject(new Error('the window would not prompt')),
  });
  try {
    await run.update.check();
    await run.update.check();

    assert.strictEqual(run.installed.length, 1, 'installed once');
    assert.strictEqual(
      site.requests.filter((url) => url === '/desktop/x.vsix').length,
      1,
      'the installed version was downloaded again'
    );
  } finally {
    fs.rmSync(run.storageDir, { recursive: true, force: true });
    await site.close();
  }
});

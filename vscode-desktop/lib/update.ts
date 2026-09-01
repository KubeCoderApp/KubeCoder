// The extension's own updater (R37). First install is a one-time manual "Install from VSIX…";
// from then on this keeps the window current: it reads the version manifest CI publishes beside
// the VSIX on kubecoder.home, compares it against the version this window is running and, finding
// a newer one, downloads the VSIX, installs it and offers a reload. VS Code's Private Marketplace
// is GitHub-Enterprise-only and stock VS Code honours no user-configured gallery, so there is no
// gallery behind any of this: two static files and a built-in install command — the job the
// workbench does once per installation, moved in here, where it runs once per extension host.
//
// Nothing here asks and nothing here reports. A check, a download or an install that fails is
// quiet and the next check tries again: nobody pressed anything to be owed an answer, and every
// open window runs this loop on its own clock, waiting on no other. Emptying the manifest URL
// setting is the off switch. The reload offer is the one thing a window raises, because the
// install is installation-wide while the reload is local to the window that runs it.
//
// Node's built-in http/https only, like lib/controller.ts, and no certificate handling of any
// kind: the extension host trusts the OS certificate store, which already holds the step-ca root
// the machine's browsers trust (R38). That assumption is unexercised here — nothing in this
// project has been run against the deployed https origin.
//
// `vscode`-free: the install and the reload are the caller's, injected. What is here is the
// decision, the two fetches and the loop.

import * as fs from 'node:fs';
import * as http from 'node:http';
import * as https from 'node:https';
import * as path from 'node:path';

// The version manifest, as the packaging script writes it
// (vscode-desktop/scripts/package-extension.sh): the version that was packaged, and where the
// VSIX is relative to the manifest itself.
export interface UpdateManifest {
  version: string;
  url: string;
}

// Every fetch here RESOLVES, to a body or to a named cause — the same never-rejects discipline
// lib/controller.ts holds to, for the same reason: a check has to be able to fail quietly, and a
// throw is not quiet.
export type Fetched<T> = { outcome: 'ok'; body: T } | { outcome: 'failed'; reason: string };

// The manifest is a few hundred bytes; the VSIX is megabytes over a home LAN.
const MANIFEST_TIMEOUT_MS = 10000;
const DOWNLOAD_TIMEOUT_MS = 120000;

// How often a window that stays open looks again. Activation is the trigger that matters — a
// desktop VS Code is opened most days — so this is the backstop under a window left running for a
// week, not a poll anything waits on.
const CHECK_INTERVAL_MS = 4 * 60 * 60 * 1000;

// What the download is written as, inside the directory the caller hands over: one file per
// version, so two windows downloading different versions into the shared directory write
// different files. The pattern is what a later download prunes the directory down by — it matches
// the fixed name earlier builds wrote as well — so the two are declared together.
export function vsixFileName(version: string): string {
  return 'kubecoder-desktop-' + version + '.vsix';
}

const VSIX_FILE_PATTERN = /^kubecoder-desktop.*\.vsix$/;

// The operator-facing copy, here rather than at the call site so the wiring tests name the same
// strings the window shows.
export const RELOAD_ACTION = 'Reload Window';

export function updateInstalledMessage(version: string): string {
  return 'KubeCoder ' + version + ' is installed. Reload the window to use it.';
}

// What a rejection is called when a failed outcome names its cause. Anything can be thrown; a
// message is what a reason can carry.
function causeOf(err: unknown): string {
  return String(err instanceof Error && err.message ? err.message : err);
}

// The published version against the running one. Both are the dotted numeric form vsce accepts
// and the packaging script stamps (`0.0.<build>`); anything else is a pair this cannot order, and
// an unorderable pair is not an update — a check that cannot tell does nothing.
export function isNewerVersion(published: string, installed: string): boolean {
  const left = versionParts(published);
  const right = versionParts(installed);
  if (left === undefined || right === undefined) {
    return false;
  }
  for (let i = 0; i < Math.max(left.length, right.length); i += 1) {
    const a = left[i] || 0;
    const b = right[i] || 0;
    if (a !== b) {
      return a > b;
    }
  }
  return false;
}

function versionParts(version: string): number[] | undefined {
  if (!/^\d+(\.\d+)*$/.test(version)) {
    return undefined;
  }
  return version.split('.').map((part) => Number(part));
}

// The parse boundary for the manifest: whatever the socket delivered becomes an UpdateManifest
// only past these checks. A missing or empty member is a manifest this cannot act on, which is a
// failed check and not an update.
export function parseUpdateManifest(text: string): UpdateManifest | undefined {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return undefined;
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    return undefined;
  }
  const candidate = parsed as Partial<UpdateManifest>;
  if (typeof candidate.version !== 'string' || candidate.version === '') {
    return undefined;
  }
  if (typeof candidate.url !== 'string' || candidate.url === '') {
    return undefined;
  }
  return { version: candidate.version, url: candidate.url };
}

// Where the VSIX is, as the manifest states it: resolved against the manifest's OWN url, so the
// served directory holds no copy of its public prefix and moves by changing the ingress location
// alone (P13, and test/publish.test.ts holds the two ends together).
export function resolveVsixUrl(manifestUrl: string, url: string): string | undefined {
  try {
    return new URL(url, manifestUrl).toString();
  } catch {
    return undefined;
  }
}

export async function readUpdateManifest(
  manifestUrl: string,
  timeoutMs = MANIFEST_TIMEOUT_MS
): Promise<Fetched<UpdateManifest>> {
  const fetched = await fetchBytes(manifestUrl, timeoutMs);
  if (fetched.outcome !== 'ok') {
    return fetched;
  }
  const manifest = parseUpdateManifest(fetched.body.toString('utf8'));
  return manifest === undefined
    ? { outcome: 'failed', reason: manifestUrl + ' is not a version manifest' }
    : { outcome: 'ok', body: manifest };
}

// Counted so a download's temporary name is unique per call as well as per process: no two
// downloads, in this window or in another, write the same one.
let downloads = 0;

// The VSIX, onto disk. The directory is the caller's — this extension's own global storage, shared
// by every window of the installation — and is created if nothing has written there yet.
//
// The bytes land under that temporary name and are renamed into place. rename(2) is atomic, so
// `filePath` is at every moment either absent or a whole VSIX, whatever the other windows are
// downloading at the time (B12).
export async function downloadVsix(
  vsixUrl: string,
  filePath: string,
  timeoutMs = DOWNLOAD_TIMEOUT_MS
): Promise<Fetched<string>> {
  const fetched = await fetchBytes(vsixUrl, timeoutMs);
  if (fetched.outcome !== 'ok') {
    return fetched;
  }
  if (fetched.body.length === 0) {
    return { outcome: 'failed', reason: vsixUrl + ' served an empty file' };
  }
  const partial = filePath + '.' + process.pid + '.' + (downloads += 1) + '.part';
  try {
    await fs.promises.mkdir(path.dirname(filePath), { recursive: true });
    await fs.promises.writeFile(partial, fetched.body);
    await fs.promises.rename(partial, filePath);
  } catch (err) {
    // A full disk, a read-only path, a scanner holding the file: the download failed the same way
    // an unreachable origin does, and the caller meets an outcome rather than a rejection. What
    // was written of it does not stay behind.
    await removeQuietly(partial);
    return { outcome: 'failed', reason: 'could not write ' + filePath + ': ' + causeOf(err) };
  }
  return { outcome: 'ok', body: filePath };
}

// One VSIX in the directory: what earlier downloads left there goes when a newer one lands, so the
// shared storage does not grow a file per version. Per entry and best-effort — another window may
// be installing the file it holds open, and a removal that fails costs a stale file.
export async function pruneVsixFiles(dir: string, keep: string): Promise<void> {
  let entries: string[];
  try {
    entries = await fs.promises.readdir(dir);
  } catch {
    return;
  }
  for (const entry of entries) {
    if (entry !== keep && VSIX_FILE_PATTERN.test(entry)) {
      await removeQuietly(path.join(dir, entry));
    }
  }
}

async function removeQuietly(filePath: string): Promise<void> {
  try {
    await fs.promises.rm(filePath, { force: true });
  } catch {
    // This directory is the extension's own scratch space and nothing reads what is left in it.
  }
}

// One GET, whole body in memory. Settles exactly once: a single-settle guard makes the late
// 'error' a timeout-driven destroy emits a no-op, and every terminal path drops the listeners and
// the socket so nothing runs after it.
//
// A redirect is a failure rather than a hop: both files are served as static files under one
// nginx location, so a `3xx` means something else is answering and following it blind is how a
// captive portal gets installed as an extension.
function fetchBytes(url: string, timeoutMs: number): Promise<Fetched<Buffer>> {
  let target: URL;
  try {
    target = new URL(url);
  } catch {
    return Promise.resolve({ outcome: 'failed', reason: 'not a URL: ' + url });
  }
  if (target.protocol !== 'https:' && target.protocol !== 'http:') {
    return Promise.resolve({
      outcome: 'failed',
      reason: 'cannot fetch over ' + target.protocol.replace(':', ''),
    });
  }

  const request =
    target.protocol === 'https:'
      ? https.request(target, { method: 'GET' })
      : http.request(target, { method: 'GET' });

  return new Promise((resolve) => {
    let settled = false;

    function settle(value: Fetched<Buffer>): void {
      if (settled) {
        return;
      }
      settled = true;
      request.removeListener('response', onResponse);
      request.removeListener('timeout', onTimeout);
      request.destroy();
      resolve(value);
    }

    function onResponse(res: http.IncomingMessage): void {
      const status = res.statusCode as number;
      if (status < 200 || status >= 300) {
        settle({ outcome: 'failed', reason: 'HTTP ' + status + ' from ' + url });
        return;
      }
      const chunks: Buffer[] = [];
      res.on('data', (chunk: Buffer) => {
        chunks.push(chunk);
      });
      res.on('end', () => {
        settle({ outcome: 'ok', body: Buffer.concat(chunks) });
      });
      res.on('error', () => {
        settle({ outcome: 'failed', reason: 'response stream error from ' + url });
      });
    }

    function onTimeout(): void {
      settle({ outcome: 'failed', reason: 'timeout after ' + timeoutMs + 'ms' });
    }

    request.on('response', onResponse);
    request.on('error', (err: unknown) => {
      settle({ outcome: 'failed', reason: causeOf(err) });
    });
    request.setTimeout(timeoutMs, onTimeout);
    request.end();
  });
}

export interface SelfUpdateOptions {
  // The manifest's URL as the setting stands, read per check so an edit takes effect without a
  // restart. Absent or blank is a window that checks nothing at all.
  manifestUrl: () => string | undefined;
  // The version this window is RUNNING, off the extension's own manifest.
  installedVersion: string;
  // Where the VSIX is written. This extension's own global storage directory, which every window
  // of the installation shares.
  storageDir: string;
  // The two host moves. `install` rejects the way the command it runs does.
  install: (filePath: string) => Promise<void>;
  offerReload: (version: string) => Promise<void>;
  intervalMs?: number;
  // The gap itself. The default is a cancellable timer; a test injects one it steps by hand, so
  // the loop's shape is asserted rather than raced.
  sleep?: (delayMs: number) => Promise<void>;
}

export class SelfUpdate {
  // The newest version this window has already installed. Installing a VSIX does not change the
  // version the RUNNING extension reports until the window reloads, so without this the next
  // check would download and install the same file again.
  private acted: string | undefined;
  private readonly intervalMs: number;
  private stopped = false;
  private timer: NodeJS.Timeout | null = null;
  private wake: (() => void) | null = null;

  constructor(private readonly options: SelfUpdateOptions) {
    this.intervalMs =
      typeof options.intervalMs === 'number' ? options.intervalMs : CHECK_INTERVAL_MS;
  }

  // Checks now, then every gap for as long as the window is open.
  start(): void {
    void this.loop();
  }

  // Ends the loop now rather than at the end of a gap it is sitting out: an unloaded extension
  // leaves no timer behind.
  dispose(): void {
    this.stopped = true;
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    const wake = this.wake;
    this.wake = null;
    if (wake) {
      wake();
    }
  }

  // One check, end to end. Public because the loop and the tests drive the same path. It never
  // rejects: `loop()` awaits it with no guard, so a throw out of here would end the window's
  // checking for good rather than costing it one gap.
  async check(): Promise<void> {
    const configured = this.options.manifestUrl();
    const manifestUrl = typeof configured === 'string' ? configured.trim() : '';
    if (manifestUrl === '') {
      return;
    }
    const read = await readUpdateManifest(manifestUrl);
    if (read.outcome !== 'ok' || this.stopped) {
      return;
    }
    const version = read.body.version;
    if (!isNewerVersion(version, this.running())) {
      return;
    }
    const vsixUrl = resolveVsixUrl(manifestUrl, read.body.url);
    if (vsixUrl === undefined) {
      return;
    }
    // A version reaches a path only past isNewerVersion(), which orders nothing but the dotted
    // numeric form — so no published manifest can name a file outside the storage directory.
    const fileName = vsixFileName(version);
    const downloaded = await downloadVsix(vsixUrl, path.join(this.options.storageDir, fileName));
    if (downloaded.outcome !== 'ok') {
      return;
    }
    await pruneVsixFiles(this.options.storageDir, fileName);
    try {
      await this.options.install(downloaded.body);
    } catch {
      // Quiet, like a failed check: the next one downloads and installs the same version again.
      return;
    }
    // Recorded before the reload is offered: a window that does not reload goes on reporting the
    // version it came up on, so without this the next check would install the same file again.
    this.acted = version;
    try {
      await this.options.offerReload(version);
    } catch {
      // check() may not reject — a throw here would end this window's checking for good. The
      // version is installed either way and the next window start runs it.
    }
  }

  // What a published version is compared against: the version installed since this window came
  // up, or the one it is running when nothing has been installed yet.
  private running(): string {
    return this.acted === undefined ? this.options.installedVersion : this.acted;
  }

  private async loop(): Promise<void> {
    while (!this.stopped) {
      await this.check();
      if (this.stopped) {
        return;
      }
      await this.pause();
    }
  }

  private pause(): Promise<void> {
    const sleep = this.options.sleep;
    return sleep ? sleep(this.intervalMs) : this.wait(this.intervalMs);
  }

  // Cancellable, like the stream's backoff: dispose() resolves it.
  private wait(delayMs: number): Promise<void> {
    return new Promise((resolve) => {
      this.wake = resolve;
      this.timer = setTimeout(() => {
        this.timer = null;
        this.wake = null;
        resolve();
      }, delayMs);
    });
  }
}

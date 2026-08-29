// The extension's own updater (R37). First install is a one-time manual "Install from VSIX…";
// from then on this keeps the window current: it reads the version manifest CI publishes beside
// the VSIX on kubecoder.home, compares it against the version this window is running and — with
// the operator's consent — downloads the VSIX, installs it and offers a reload. VS Code's Private
// Marketplace is GitHub-Enterprise-only and stock VS Code honours no user-configured gallery, so
// there is no gallery behind any of this: two static files and a built-in install command.
//
// A failed CHECK is quiet. A laptop off the home network cannot reach kubecoder.home, and an
// unreachable manifest is not something to interrupt the operator about — it is reported to
// nobody and the next check tries again. Past the operator's consent, every failure says so: they
// pressed a button and are owed the answer.
//
// Node's built-in http/https only, like lib/controller.ts, and no certificate handling of any
// kind: the extension host trusts the OS certificate store, which already holds the step-ca root
// the machine's browsers trust (R38). That assumption is unexercised here — nothing in this
// project has been run against the deployed https origin.
//
// `vscode`-free: the consent, the install and the reload are the caller's, injected. What is here
// is the decision, the two fetches and the loop.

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

// The file the download is written to, inside the directory the caller hands over. One name, so a
// window that updates twice leaves one file behind rather than one per version.
export const VSIX_FILE_NAME = 'kubecoder-desktop.vsix';

// The operator-facing copy, here rather than at the call site so the wiring tests name the same
// strings the window shows.
export const UPDATE_ACTION = 'Update';
export const RELOAD_ACTION = 'Reload Window';

export function updateAvailableMessage(version: string, installed: string): string {
  return 'KubeCoder ' + version + ' is available — this window is running ' + installed + '.';
}

export function updateInstalledMessage(version: string): string {
  return 'KubeCoder ' + version + ' is installed. Reload the window to use it.';
}

export function updateFailureMessage(version: string, reason: string): string {
  return 'KubeCoder: could not install ' + version + ' — ' + reason;
}

// The install landed and only the reload prompt failed, so this names what is true: the new
// version is on disk and the next window start runs it.
export function reloadFailureMessage(version: string, reason: string): string {
  return (
    'KubeCoder ' + version + ' is installed, but this window could not offer a reload — ' + reason
  );
}

// What a rejection is called when it is reported. Anything can be thrown; a message is what the
// operator can act on.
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

// The VSIX, onto disk. The directory is the caller's — this extension's own global storage — and
// is created if the window has never written there.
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
  try {
    await fs.promises.mkdir(path.dirname(filePath), { recursive: true });
    await fs.promises.writeFile(filePath, fetched.body);
  } catch (err) {
    // A full disk, a read-only path, a scanner holding the file: the download failed the same way
    // an unreachable origin does, and the caller reports it rather than meeting a rejection.
    return { outcome: 'failed', reason: 'could not write ' + filePath + ': ' + causeOf(err) };
  }
  return { outcome: 'ok', body: filePath };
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
  // Where the VSIX is written. This extension's own global storage directory, so the file the
  // install command is pointed at is one nothing else writes.
  storageDir: string;
  // The operator's consent, and the three host moves behind it. `install` rejects the way the
  // command it runs does.
  confirm: (version: string, installed: string) => Promise<boolean>;
  install: (filePath: string) => Promise<void>;
  offerReload: (version: string) => Promise<void>;
  // A failure PAST the consent. A failed check reaches nobody, so nothing else calls this.
  report: (message: string) => void;
  intervalMs?: number;
  // The gap itself. The default is a cancellable timer; a test injects one it steps by hand, so
  // the loop's shape is asserted rather than raced.
  sleep?: (delayMs: number) => Promise<void>;
}

export class SelfUpdate {
  // The newest version this window has already put to the operator — installed, or offered and
  // turned down. Installing a VSIX does not change the version the RUNNING extension reports
  // until the window reloads, so without this the next check would download and install the same
  // file again; a decline is remembered for the same window rather than re-asked every gap.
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
    let consented: boolean;
    try {
      consented = await this.options.confirm(version, this.options.installedVersion);
    } catch {
      // The prompt itself failed, so nobody was asked and nobody is owed an answer: this is a
      // failed check, which is quiet, and the next one puts the same version up again.
      return;
    }
    if (!consented) {
      this.acted = version;
      return;
    }

    // Past the consent. Everything below reports what it meets.
    const filePath = path.join(this.options.storageDir, VSIX_FILE_NAME);
    const downloaded = await downloadVsix(vsixUrl, filePath);
    if (downloaded.outcome !== 'ok') {
      this.options.report(updateFailureMessage(version, downloaded.reason));
      return;
    }
    try {
      await this.options.install(downloaded.body);
    } catch (err) {
      this.options.report(updateFailureMessage(version, causeOf(err)));
      return;
    }
    // Recorded before the reload is offered: declining one leaves this window running the old
    // version with the new one installed, and re-installing it on the next check would put the
    // same prompt up again. A reload prompt that fails is past that point too — the version is
    // installed either way, so it is named as such rather than re-offered.
    this.acted = version;
    try {
      await this.options.offerReload(version);
    } catch (err) {
      this.options.report(reloadFailureMessage(version, causeOf(err)));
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

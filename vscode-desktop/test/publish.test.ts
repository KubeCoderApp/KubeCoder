import { test } from 'node:test';
import * as assert from 'node:assert';
import * as fs from 'node:fs';
import * as path from 'node:path';

// The suite runs from the compiled mirror under out/, so this subproject sits two levels up
// (tsconfig.json) and the repository root one further.
const PROJECT_DIR = path.resolve(__dirname, '../..');
const REPO_ROOT = path.resolve(PROJECT_DIR, '..');

function repoFile(relative: string): string {
  return fs.readFileSync(path.join(REPO_ROOT, relative), 'utf8');
}

const SCRIPT = repoFile('vscode-desktop/scripts/package-extension.sh');
const DOCKERFILE = repoFile('manual/Dockerfile');
const INGRESS = repoFile('controller/ingress/nginx.conf');
const JENKINSFILE = repoFile('Jenkinsfile');

// R37/R41: the packaging script's constants block is the SINGLE source of the published layout —
// where the artifacts are staged, what they are called and the public prefix they land under.
// Everything below derives from it, so a rename there reddens rather than silently staging the
// VSIX where nothing serves it.
function constant(name: string, pattern = '[^"$]*'): string {
  const match = new RegExp(`^${name}="(${pattern})"$`, 'm').exec(SCRIPT);
  assert.ok(match, `scripts/package-extension.sh declares no ${name}`);
  return match[1];
}

const PUBLISH_DIR = constant('publish_dir');
const VSIX_NAME = constant('vsix_name');
const MANIFEST_NAME = constant('manifest_name');
const STAGE_DIR = 'vscode-desktop/' + constant('build_dir', '\\$\\{ext_dir\\}/[^"]*').split('/').pop();

// The manifest the script writes, with its two shell expansions resolved. Proves it is JSON and
// that `url` is a sibling of the manifest rather than a copy of the public prefix.
function stagedManifest(version: string): { version: string; url: string } {
  const heredoc = /<<JSON\n([\s\S]*?)\nJSON\n/.exec(SCRIPT);
  assert.ok(heredoc, 'scripts/package-extension.sh writes no manifest heredoc');
  return JSON.parse(
    heredoc[1].replace(/\$\{version\}/g, version).replace(/\$\{vsix_name\}/g, VSIX_NAME),
  );
}

// The `location <prefix>/ { proxy_pass <upstream>; }` pair the pod ingress declares for a prefix.
function ingressRoute(prefix: string): string {
  const match = new RegExp(`location /${prefix}/ \\{[^}]*?proxy_pass (\\S+?);`).exec(INGRESS);
  assert.ok(match, `controller/ingress/nginx.conf routes nothing to /${prefix}/`);
  return match[1];
}

test('the version manifest states the packaged version and points at its sibling vsix', () => {
  const manifest = stagedManifest('0.0.4242');

  assert.strictEqual(manifest.version, '0.0.4242');
  // P14 resolves `url` against the manifest's own url, so the served directory carries no copy of
  // its public prefix and moves by changing the ingress location alone.
  assert.strictEqual(
    new URL(manifest.url, `https://kubecoder.home/${PUBLISH_DIR}/${MANIFEST_NAME}`).pathname,
    `/${PUBLISH_DIR}/${VSIX_NAME}`,
  );
});

test('the manual image serves the staged directory next to the site', () => {
  // The manual's own site COPY names the nginx root; the artifacts are its sibling, so they are
  // one container's files and reach the operator through one sidecar.
  const site = /COPY --from=build \/site (\S+)\/help$/m.exec(DOCKERFILE);
  assert.ok(site, 'manual/Dockerfile no longer copies the site to a nginx root');

  assert.ok(
    DOCKERFILE.includes(`COPY ${STAGE_DIR} ${site[1]}/${PUBLISH_DIR}\n`),
    `manual/Dockerfile does not copy ${STAGE_DIR} to ${site[1]}/${PUBLISH_DIR}`,
  );
});

test('the pod ingress routes the published prefix to the manual sidecar, unstripped', () => {
  // Derived from /help/, not written out: both prefixes reach the SAME sidecar, and both keep
  // their prefix on the proxy_pass — the files sit under it on disk.
  assert.strictEqual(
    ingressRoute(PUBLISH_DIR),
    ingressRoute('help').replace('/help/', `/${PUBLISH_DIR}/`),
  );
});

test('CI packages the extension before the manual image is built', () => {
  const packaged = JENKINSFILE.indexOf(`${STAGE_DIR.split('/')[0]}/scripts/package-extension.sh`);
  const manualImage = JENKINSFILE.indexOf("stage('Build kubecoder-manual')");

  assert.ok(packaged >= 0, 'CI never runs the desktop packaging script');
  assert.ok(manualImage >= 0, 'CI no longer builds the manual image');
  // A Jenkins workspace persists between builds, so packaging after the image would publish the
  // PREVIOUS build's artifacts rather than failing.
  assert.ok(packaged < manualImage, 'the manual image is built before the VSIX is packaged');
  assert.ok(
    JENKINSFILE.includes(`test -s ${STAGE_DIR}/${VSIX_NAME}`),
    'CI does not assert the packaged VSIX is non-empty',
  );
});

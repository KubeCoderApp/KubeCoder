import { after, before, test } from 'node:test';
import * as assert from 'node:assert';
import { execFileSync, spawnSync } from 'node:child_process';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { CONFIG_SECTION, CONTROLLER_URL_SETTING, UPDATE_MANIFEST_URL_SETTING } from '../lib/views';
import { HELP_PATH } from '../lib/controller';
import { resolveVsixUrl } from '../lib/update';

// The suite runs from the compiled mirror under out/, so this subproject sits two levels up
// (tsconfig.json) and the repository root one further.
const PROJECT_DIR = path.resolve(__dirname, '../..');
const REPO_ROOT = path.resolve(PROJECT_DIR, '..');

function repoFile(relative: string): string {
  return fs.readFileSync(path.join(REPO_ROOT, relative), 'utf8');
}

// The extension's own manifest, for the setting the installed extension polls. Required rather
// than imported: the path resolves from the emitted file, not from this one.
const extensionManifest: {
  contributes: { configuration: { properties: Record<string, { default: string }> } };
} = require('../../package.json');

const SCRIPT = repoFile('vscode-desktop/scripts/package-extension.sh');
const DOCKERFILE = repoFile('manual/Dockerfile');
const ENTRYPOINT_DIR = 'manual/docker-entrypoint.d/';
const PUBLISH_SCRIPT = '50-publish-desktop-extension.sh';
const PUBLISH_SOURCE = repoFile(ENTRYPOINT_DIR + PUBLISH_SCRIPT);
const NGINX = repoFile('manual/nginx.conf');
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

test('the manual image serves the published directory next to the site', () => {
  // The site is served from the same nginx root, so both are one container's files and reach the
  // operator through one sidecar.
  const root = /^ +root (\S+);$/m.exec(NGINX);
  assert.ok(root, 'manual/nginx.conf names no root');

  // The stock entrypoint passes no argument, so the script's defaults are what runs in the image.
  const staged = /^staged="\$\{1:-(\S+)\}"$/m.exec(PUBLISH_SOURCE);
  const served = /^served="\$\{2:-(\S+)\}"$/m.exec(PUBLISH_SOURCE);
  assert.ok(staged && served, `${PUBLISH_SCRIPT} declares no default directories`);

  assert.strictEqual(served[1], `${root[1]}/${PUBLISH_DIR}`);
  assert.ok(
    DOCKERFILE.includes(`COPY ${STAGE_DIR} ${staged[1]}\n`),
    `manual/Dockerfile does not copy ${STAGE_DIR} to ${staged[1]}`,
  );
  // The staged package holds the example address, so the image offers it nowhere itself.
  assert.ok(!staged[1].startsWith(root[1] + '/'), 'the staged package is below the nginx root');
});

test('the manual image runs the publishing script at its start', () => {
  for (const name of [PUBLISH_SCRIPT, 'publish_desktop_extension.py']) {
    assert.ok(
      DOCKERFILE.includes(`COPY ${ENTRYPOINT_DIR}${name} /docker-entrypoint.d/\n`),
      `manual/Dockerfile does not ship ${name}`,
    );
  }
  // The stock entrypoint skips a script without the executable bit.
  fs.accessSync(path.join(REPO_ROOT, ENTRYPOINT_DIR, PUBLISH_SCRIPT), fs.constants.X_OK);
});

test('the pod ingress routes the published prefix to the manual sidecar, unstripped', () => {
  // Derived from /help/, not written out: both prefixes reach the SAME sidecar, and both keep
  // their prefix on the proxy_pass — the files sit under it on disk.
  assert.strictEqual(
    ingressRoute(PUBLISH_DIR),
    ingressRoute('help').replace('/help/', `/${PUBLISH_DIR}/`),
  );
});

// R10: the help button opens this prefix on the controller's own origin, so the prefix has to be
// one the pod ingress hands to the manual sidecar rather than to the controller. Held against the
// ingress, not restated: moving the manual's location without moving the button reddens here.
test('the help button opens the prefix the pod ingress serves the manual on', () => {
  assert.match(HELP_PATH, /^\/[a-z-]+\/$/);
  assert.strictEqual(ingressRoute(HELP_PATH.slice(1, -1)), ingressRoute('help'));
});

test('CI packages the extension before the manual image is built', () => {
  const packaged = JENKINSFILE.indexOf(`${STAGE_DIR.split('/')[0]}/scripts/package-extension.sh`);
  const manualImage = JENKINSFILE.indexOf("stage('Build kubecoder-manual image')");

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

// R37: the URL an installed extension polls defaults to the manifest THIS script publishes. Both
// halves are derived — the origin off the controller URL's own default, since one nginx sidecar
// behind the pod ingress serves the controller's API and these two files alike, and the path off
// the constants block above — so moving the published prefix or renaming either file reddens here
// rather than leaving every installed extension polling a path nothing serves.
test('the self-update polls the manifest this script publishes, and downloads its vsix', () => {
  const properties = extensionManifest.contributes.configuration.properties;
  const origin = properties[CONFIG_SECTION + '.' + CONTROLLER_URL_SETTING].default;
  const manifestUrl = properties[CONFIG_SECTION + '.' + UPDATE_MANIFEST_URL_SETTING].default;

  assert.strictEqual(manifestUrl, `${origin}/${PUBLISH_DIR}/${MANIFEST_NAME}`);
  // And what it downloads is the VSIX this script stages beside it: the manifest's own `url`,
  // through the extension's own resolver.
  assert.strictEqual(
    resolveVsixUrl(manifestUrl, stagedManifest('0.0.4242').url),
    `${origin}/${PUBLISH_DIR}/${VSIX_NAME}`
  );
});

// What a container's start does to the package, on a package that vsce made. Packaging compiles
// into the directory it packages, and this suite is running from out/, so it is done in a copy.
const VERSION = '0.0.4242';
const EXAMPLE_ORIGIN = 'https://kubecoder.example.com';
let workDir: string;
let stagedDir: string;

before(() => {
  workDir = fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-publish-'));
  stagedDir = path.join(workDir, 'staged');
  fs.mkdirSync(stagedDir);

  const sources = path.join(workDir, 'sources');
  const left = ['node_modules', 'out', 'build'].map((name) => path.join(PROJECT_DIR, name));
  fs.cpSync(PROJECT_DIR, sources, { recursive: true, filter: (from) => !left.includes(from) });
  fs.symlinkSync(path.join(PROJECT_DIR, 'node_modules'), path.join(sources, 'node_modules'));
  execFileSync(
    path.join(sources, 'node_modules/.bin/vsce'),
    [
      'package', VERSION, '--no-update-package-json', '--no-git-tag-version',
      '-o', path.join(stagedDir, VSIX_NAME),
    ],
    { cwd: sources, stdio: 'pipe' },
  );
  fs.writeFileSync(
    path.join(stagedDir, MANIFEST_NAME),
    JSON.stringify(stagedManifest(VERSION), null, 2) + '\n',
  );
});

after(() => fs.rmSync(workDir, { recursive: true, force: true }));

// One container start: the directory it serves from, and how the script ended. `variables` is laid
// over an environment that names no address.
function start(
  variables: NodeJS.ProcessEnv,
  { staged = stagedDir, served = path.join(fs.mkdtempSync(path.join(workDir, 'html-')), PUBLISH_DIR) } = {},
): { served: string; status: number | null; stderr: string } {
  const env = { ...process.env, KUBECODER_EXTERNAL_BASE_URL: undefined, ...variables };
  const run = spawnSync(path.join(REPO_ROOT, ENTRYPOINT_DIR, PUBLISH_SCRIPT), [staged, served], {
    env,
    encoding: 'utf8',
  });
  return { served, status: run.status, stderr: run.stderr };
}

// A package's entries in order, with their content, as `unzip` reads them: a second implementation
// beside the one that wrote the package, and one that checks every entry's CRC.
function contents(vsix: string): { name: string; content: string }[] {
  const names = execFileSync('unzip', ['-Z1', vsix], { encoding: 'utf8' }).trimEnd().split('\n');
  const unpacked = fs.mkdtempSync(path.join(workDir, 'unpacked-'));
  execFileSync('unzip', ['-q', vsix, '-d', unpacked]);
  return names.map((name) => ({ name, content: fs.readFileSync(path.join(unpacked, name), 'utf8') }));
}

for (const [instance, given, origin] of [
  ['dev', 'https://kubecoder-dev.home', 'https://kubecoder-dev.home'],
  ['production', 'https://kubecoder.home', 'https://kubecoder.home'],
  ['one whose address ends in a slash', 'https://kubecoder.home:8443/', 'https://kubecoder.home:8443'],
]) {
  test(`the package offered by ${instance} starts out pointing at it`, () => {
    const { served, status, stderr } = start({ KUBECODER_EXTERNAL_BASE_URL: given });
    assert.strictEqual(status, 0, stderr);
    assert.deepStrictEqual(fs.readdirSync(served).sort(), [VSIX_NAME, MANIFEST_NAME].sort());

    const offered = contents(path.join(served, VSIX_NAME));
    const manifest = offered.find((entry) => entry.name === 'extension/package.json');
    assert.ok(manifest, 'the offered package has no package.json');
    const { version, contributes } = JSON.parse(manifest.content);
    const properties = contributes.configuration.properties;
    assert.strictEqual(properties[CONFIG_SECTION + '.' + CONTROLLER_URL_SETTING].default, origin);
    assert.strictEqual(
      properties[CONFIG_SECTION + '.' + UPDATE_MANIFEST_URL_SETTING].default,
      `${origin}/${PUBLISH_DIR}/${MANIFEST_NAME}`,
    );

    // Nothing else moved: the entries, their order and every other byte are the build's, and the
    // version manifest beside the package is the one the build wrote.
    assert.deepStrictEqual(
      offered,
      contents(path.join(stagedDir, VSIX_NAME)).map(({ name, content }) => ({
        name,
        content: name === manifest.name ? content.replaceAll(EXAMPLE_ORIGIN, origin) : content,
      })),
    );
    assert.strictEqual(
      fs.readFileSync(path.join(served, MANIFEST_NAME), 'utf8'),
      fs.readFileSync(path.join(stagedDir, MANIFEST_NAME), 'utf8'),
    );
    assert.strictEqual(version, VERSION);
  });
}

// An installed extension takes any newer version it is offered, so a package that still has the
// example address in it would cut it off from its updates for good. And the container has to start
// either way: the controller's pod is out of its Service for as long as one of its containers is
// down.
for (const [described, address] of [
  ['no address', undefined],
  ['an empty address', ''],
  ['an address of slashes alone', '/'],
] as const) {
  test(`an instance with ${described} offers nothing, and its container starts`, () => {
    const { served, status } = start({ KUBECODER_EXTERNAL_BASE_URL: address });
    assert.strictEqual(status, 0);
    assert.strictEqual(fs.existsSync(served), false);
  });
}

const ADDRESS = { KUBECODER_EXTERNAL_BASE_URL: 'https://kubecoder-dev.home' };

test('a rewrite that fails offers nothing, not even what an earlier start offered', () => {
  // One byte of the last entry's data, just ahead of the archive's directory, is damaged: the
  // rewrite stops with most of the package written.
  const damaged = path.join(workDir, 'damaged');
  fs.cpSync(stagedDir, damaged, { recursive: true });
  const vsix = fs.readFileSync(path.join(damaged, VSIX_NAME));
  vsix[vsix.indexOf('PK\x01\x02', 0, 'latin1') - 200] ^= 0xff;
  fs.writeFileSync(path.join(damaged, VSIX_NAME), vsix);

  const { served } = start(ADDRESS);
  assert.ok(fs.existsSync(path.join(served, MANIFEST_NAME)));

  assert.strictEqual(start(ADDRESS, { staged: damaged, served }).status, 0);
  assert.strictEqual(fs.existsSync(served), false);
});

test('a container started again offers the package again', () => {
  const { served } = start(ADDRESS);
  const first = fs.readFileSync(path.join(served, VSIX_NAME));

  assert.strictEqual(start(ADDRESS, { served }).status, 0);
  assert.deepStrictEqual(fs.readFileSync(path.join(served, VSIX_NAME)), first);
  assert.ok(fs.existsSync(path.join(served, MANIFEST_NAME)));
});

// An instance whose settings hold no address learns it while it serves, and a load balancer may give
// it another one later.
test('another address replaces the package, and a download under way gets the old one whole', () => {
  const ANOTHER = { KUBECODER_EXTERNAL_BASE_URL: 'http://192.0.2.10' };
  const { served } = start(ADDRESS);
  const first = fs.readFileSync(path.join(served, VSIX_NAME));
  const download = fs.openSync(path.join(served, VSIX_NAME), 'r');
  try {
    assert.strictEqual(start(ANOTHER, { served }).status, 0);
    assert.deepStrictEqual(fs.readFileSync(download), first);
  } finally {
    fs.closeSync(download);
  }

  const fresh = start(ANOTHER).served;
  for (const name of [VSIX_NAME, MANIFEST_NAME]) {
    assert.deepStrictEqual(
      fs.readFileSync(path.join(served, name)),
      fs.readFileSync(path.join(fresh, name)),
    );
  }
  assert.deepStrictEqual(fs.readdirSync(path.dirname(served)), [PUBLISH_DIR]);
});

test('an image without python3 offers nothing, and its container starts', () => {
  const bin = fs.mkdtempSync(path.join(workDir, 'bin-'));
  fs.symlinkSync('/bin/rm', path.join(bin, 'rm'));
  const { served, status } = start({ ...ADDRESS, PATH: bin });
  assert.strictEqual(status, 0);
  assert.strictEqual(fs.existsSync(served), false);
});

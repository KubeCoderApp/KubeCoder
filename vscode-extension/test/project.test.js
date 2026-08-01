'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {
  resolveEnvJsonPath,
  resolveRepoDir,
  resolvePrimaryRepoDir,
  projectManifestPath,
  projectManifestExists,
  writeExampleManifest,
  missingManifestReport,
  unresolvedReport,
  writeFailureMessage,
  ENV_JSON_ENV_VAR,
  DEFAULT_ENV_JSON,
  EXAMPLE_MANIFEST,
} = require('../lib/project');

function tempDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-project-'));
}

// Writes an env.json into a fresh temp dir and returns the environ that points at it.
function envPointingAt(body) {
  const dir = tempDir();
  const file = path.join(dir, 'env.json');
  fs.writeFileSync(file, typeof body === 'string' ? body : JSON.stringify(body));
  return { [ENV_JSON_ENV_VAR]: file };
}

test('reads the manifest from the env var, defaulting to the worker\'s own path', () => {
  assert.strictEqual(resolveEnvJsonPath({ [ENV_JSON_ENV_VAR]: '/tmp/env.json' }), '/tmp/env.json');
  assert.strictEqual(resolveEnvJsonPath({}), DEFAULT_ENV_JSON);
  assert.strictEqual(resolveEnvJsonPath({ [ENV_JSON_ENV_VAR]: '' }), DEFAULT_ENV_JSON);
  assert.strictEqual(resolveEnvJsonPath(undefined), '/etc/kubecoder/env.json');
});

// The join is the whole point: a repoDirs entry is a bare directory NAME, so an unjoined
// entry would resolve against whatever directory the extension host sits in. The absolute
// branch mirrors config.ResolveLaunchCwd's IsAbs check — no /work/work double-join.
test('resolves a repo dir with the worker\'s single cwd rule', () => {
  assert.strictEqual(resolveRepoDir('/work', 'KubeCoder'), '/work/KubeCoder');
  assert.strictEqual(resolveRepoDir('/elsewhere', 'KubeCoder'), '/elsewhere/KubeCoder');
  assert.strictEqual(resolveRepoDir('/work', '/work/KubeCoder'), '/work/KubeCoder');
});

test('resolves the primary repo as repoDirs[0] joined onto the work root', () => {
  const env = envPointingAt({ repoDirs: ['KubeCoder', 'KubeCoderSpecs', 'HelmCharts'] });
  assert.deepStrictEqual(resolvePrimaryRepoDir(env, '/work'), {
    outcome: 'ok',
    dir: '/work/KubeCoder',
  });
  assert.deepStrictEqual(resolvePrimaryRepoDir(env, '/somewhere'), {
    outcome: 'ok',
    dir: '/somewhere/KubeCoder',
  });
});

// C1: repoDirs is absent from the minimal legal env.json. No fallback directory is
// invented — there is no directory these commands could honestly run in.
test('reports an unresolved primary repo rather than inventing one', () => {
  for (const body of [{}, { repoDirs: [] }, { repoDirs: ['', 'Other'] }, { repoDirs: 'KubeCoder' }]) {
    const read = resolvePrimaryRepoDir(envPointingAt(body), '/work');
    assert.strictEqual(read.outcome, 'unresolved', JSON.stringify(body));
    assert.match(read.reason, /names no repoDirs/);
  }
});

test('reports an unreadable or malformed env.json by its cause', () => {
  const missing = resolvePrimaryRepoDir({ [ENV_JSON_ENV_VAR]: '/nonexistent/env.json' }, '/work');
  assert.strictEqual(missing.outcome, 'unresolved');
  assert.match(missing.reason, /could not be read/);
  assert.match(missing.reason, /\/nonexistent\/env\.json/);

  const malformed = resolvePrimaryRepoDir(envPointingAt('{ not json'), '/work');
  assert.strictEqual(malformed.outcome, 'unresolved');
  assert.match(malformed.reason, /is not valid JSON/);
});

// The same location `kc project` reads: <repo>/.kubecoder/project.yaml, no tree-walk.
test('locates the manifest beside config.yaml in the repo root', () => {
  assert.strictEqual(
    projectManifestPath('/work/KubeCoder'),
    '/work/KubeCoder/.kubecoder/project.yaml'
  );
});

test('stats the manifest at every call, caching nothing', () => {
  const repo = tempDir();
  assert.strictEqual(projectManifestExists(repo), false);
  fs.mkdirSync(path.join(repo, '.kubecoder'));
  fs.writeFileSync(path.join(repo, '.kubecoder', 'project.yaml'), 'projects: {}\n');
  // The same repo, no re-construction: a manifest that appears after the first check is
  // seen by the next one, which is what makes the no-watcher/no-context-key shape correct.
  assert.strictEqual(projectManifestExists(repo), true);
});

test('creates the starter manifest, making .kubecoder if it is missing', () => {
  const repo = tempDir();
  const written = writeExampleManifest(repo);
  assert.deepStrictEqual(written, {
    outcome: 'created',
    path: path.join(repo, '.kubecoder', 'project.yaml'),
  });
  assert.strictEqual(fs.readFileSync(written.path, 'utf8'), EXAMPLE_MANIFEST);
});

// The starter manifest configures nothing and claims nothing: every non-blank line is a
// comment, which `kc project` reads as a valid manifest with no components.
test('writes a starter manifest that is entirely commented out', () => {
  for (const line of EXAMPLE_MANIFEST.split('\n')) {
    assert.ok(line === '' || line.startsWith('#'), 'uncommented line: ' + line);
  }
  assert.match(EXAMPLE_MANIFEST, /# projects:/);
});

// A manifest that appeared between the precondition check and the operator accepting the
// offer must survive: this offer creates a starting point, it never replaces a real one.
test('never overwrites a manifest that appeared since the check', () => {
  const repo = tempDir();
  fs.mkdirSync(path.join(repo, '.kubecoder'));
  const target = path.join(repo, '.kubecoder', 'project.yaml');
  fs.writeFileSync(target, 'projects:\n  root:\n    build: make\n');

  assert.deepStrictEqual(writeExampleManifest(repo), { outcome: 'exists', path: target });
  assert.strictEqual(fs.readFileSync(target, 'utf8'), 'projects:\n  root:\n    build: make\n');
});

test('reports a failed create by its cause rather than throwing', () => {
  const repo = tempDir();
  // A regular file where .kubecoder must be a directory. The mkdir raises EEXIST on it — the
  // same code a manifest already on disk raises — so this also pins that the two are told
  // apart: an undirectory is a failure to report, not "the manifest is already there".
  fs.writeFileSync(path.join(repo, '.kubecoder'), 'not a directory');
  const written = writeExampleManifest(repo);
  assert.strictEqual(written.outcome, 'failed');
  assert.strictEqual(written.path, path.join(repo, '.kubecoder', 'project.yaml'));
  assert.ok(written.reason.length > 0);
  assert.match(writeFailureMessage(written), /could not create/);
});

// The notification alone has to say what is wrong and what to do, because it is the whole
// surface: it names the file it wants and the verb that wanted it.
test('offers to create the manifest, naming the file and the verb', () => {
  const report = missingManifestReport('/work/KubeCoder', 'build');
  assert.match(report.message, /\/work\/KubeCoder\/\.kubecoder\/project\.yaml/);
  assert.match(report.message, /kc project build/);
  assert.strictEqual(report.button, 'Create project.yaml');
});

// C1's ruled shape: the same kind of error, minus the offer — there is no directory to
// create a manifest in.
test('reports a missing primary repo with no create offer', () => {
  const report = unresolvedReport('the environment manifest /etc/kubecoder/env.json names no repoDirs');
  assert.match(report.message, /names no repoDirs/);
  assert.strictEqual('button' in report, false);
});

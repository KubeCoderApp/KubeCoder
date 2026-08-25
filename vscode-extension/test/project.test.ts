import { test } from 'node:test';
import * as assert from 'node:assert';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import {
  resolveEnvJsonPath,
  resolveRepoDir,
  resolvePrimaryRepoDir,
  projectManifestPath,
  projectManifestExists,
  planProjectCommand,
  writeExampleManifest,
  followManifestOffer,
  missingManifestReport,
  unresolvedReport,
  writeFailureMessage,
  ENV_JSON_ENV_VAR,
  DEFAULT_ENV_JSON,
  EXAMPLE_MANIFEST,
} from '../lib/project';
// The routing reads `guarded` off the shipped table rather than a fixture, so a verb that
// changed sides there is a failure here.
import { PROJECT_COMMANDS } from '../lib/commands';

function tempDir(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'kubecoder-project-'));
}

// Writes an env.json into a fresh temp dir and returns the environ that points at it. The
// body is `unknown` because several fixtures below are deliberately not legal env.json —
// a repoDirs that is a string, a body that is not JSON at all.
function envPointingAt(body: unknown): NodeJS.ProcessEnv {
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

// A work root holding one repo directory, and the environ naming it first.
function workRootWithRepo(name: string): string {
  const workRoot = tempDir();
  fs.mkdirSync(path.join(workRoot, name));
  return workRoot;
}

test('resolves the primary repo as repoDirs[0] joined onto the work root', () => {
  const env = envPointingAt({ repoDirs: ['KubeCoder', 'KubeCoderSpecs', 'HelmCharts'] });
  const workRoot = workRootWithRepo('KubeCoder');
  assert.deepStrictEqual(resolvePrimaryRepoDir(env, workRoot), {
    outcome: 'ok',
    dir: path.join(workRoot, 'KubeCoder'),
  });

  const elsewhere = workRootWithRepo('KubeCoder');
  const read = resolvePrimaryRepoDir(env, elsewhere);
  assert.strictEqual(read.outcome, 'ok');
  assert.strictEqual(read.dir, path.join(elsewhere, 'KubeCoder'));
});

// The repo has to be on disk to be resolved. Everything downstream writes or runs inside
// the directory this hands back, and a named-but-absent one is the reachable path to
// creating it — which wedges every later `kc env restart` (the clone refuses a non-empty
// destination with no .git, and bring-up never deletes).
test('reports a primary repo that is not on disk rather than resolving to it', () => {
  const read = resolvePrimaryRepoDir(envPointingAt({ repoDirs: ['KubeCoder'] }), tempDir());
  assert.strictEqual(read.outcome, 'unresolved');
  assert.match(read.reason, /"KubeCoder"/);
  assert.match(read.reason, /does not exist/);
});

// The other half of the same rule: what is at the path has to be a DIRECTORY. A regular
// file passes a bare existence check while being no repository at all — and everything
// downstream would then write inside it.
test('reports a regular file at the primary repo path rather than resolving to it', () => {
  const workRoot = tempDir();
  fs.writeFileSync(path.join(workRoot, 'KubeCoder'), 'not a repository');
  const read = resolvePrimaryRepoDir(envPointingAt({ repoDirs: ['KubeCoder'] }), workRoot);
  assert.strictEqual(read.outcome, 'unresolved');
  assert.match(read.reason, /"KubeCoder"/);
  assert.match(read.reason, /is not a directory/);
});

// The third answer to the same question: a path `statSync` cannot resolve at all. A symlink
// loop raises ELOOP, an unsearchable parent EACCES, and `throwIfNoEntry: false` suppresses
// neither — so without a catch the palette handler surfaces VS Code's generic
// command-failed toast instead of the repo-dir report the guard exists to produce.
test('reports a primary repo path that cannot be stat-ed rather than throwing', () => {
  const workRoot = tempDir();
  const repo = path.join(workRoot, 'KubeCoder');
  fs.symlinkSync(repo, repo);

  const read = resolvePrimaryRepoDir(envPointingAt({ repoDirs: ['KubeCoder'] }), workRoot);
  assert.strictEqual(read.outcome, 'unresolved');
  assert.match(read.reason, /"KubeCoder"/);
  assert.match(read.reason, /could not be read/);
  assert.match(read.reason, /ELOOP/);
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

// The surface's one decision: which verbs gate, and what a gated verb does when the
// manifest is absent. Routed over the shipped table, so the `guarded` flags and the
// routing that reads them cannot drift apart.
test('offers the manifest for every guarded verb, and runs info regardless', () => {
  const workRoot = workRootWithRepo('KubeCoder');
  const dir = path.join(workRoot, 'KubeCoder');
  const env = envPointingAt({ repoDirs: ['KubeCoder'] });
  for (const spec of PROJECT_COMMANDS) {
    assert.deepStrictEqual(
      planProjectCommand(spec, env, workRoot),
      spec.guarded ? { action: 'offer', dir } : { action: 'run', dir },
      spec.verb
    );
  }
});

test('runs every verb once the manifest is there', () => {
  const workRoot = workRootWithRepo('KubeCoder');
  const dir = path.join(workRoot, 'KubeCoder');
  fs.mkdirSync(path.join(dir, '.kubecoder'));
  fs.writeFileSync(path.join(dir, '.kubecoder', 'project.yaml'), 'projects: {}\n');
  const env = envPointingAt({ repoDirs: ['KubeCoder'] });
  for (const spec of PROJECT_COMMANDS) {
    assert.deepStrictEqual(planProjectCommand(spec, env, workRoot), { action: 'run', dir }, spec.verb);
  }
});

// No repo, no offer: the create-offer writes inside the primary repo, so it must never be
// reached for a repo that is not there — which is also what keeps the ungated `info` from
// opening a terminal on a cwd that does not exist.
test('reports no primary repo instead of offering to create one in it', () => {
  const workRoot = tempDir();
  const env = envPointingAt({ repoDirs: ['KubeCoder'] });
  for (const spec of PROJECT_COMMANDS) {
    const plan = planProjectCommand(spec, env, workRoot);
    assert.strictEqual(plan.action, 'unresolved', spec.verb);
    assert.match(plan.reason, /does not exist/);
  }
  assert.deepStrictEqual(fs.readdirSync(workRoot), []);
});

// A file at the repo path is the second way to reach the offer over something that is not a
// repository — it would write `.kubecoder/` inside a regular file's own path.
test('reports a file at the repo path instead of offering to create a manifest under it', () => {
  const workRoot = tempDir();
  fs.writeFileSync(path.join(workRoot, 'KubeCoder'), 'not a repository');
  const env = envPointingAt({ repoDirs: ['KubeCoder'] });
  for (const spec of PROJECT_COMMANDS) {
    const plan = planProjectCommand(spec, env, workRoot);
    assert.strictEqual(plan.action, 'unresolved', spec.verb);
    assert.match(plan.reason, /is not a directory/);
  }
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

// The offer's mkdir is recursive, so a repo directory that went away between the plan and
// the operator pressing the button would be created by it — a `/work/<Repo>` with no `.git`
// that no later `kc env restart` heals. It reports instead, and leaves the path as it found it.
test('recreates nothing when the repo directory vanished while the offer stood', () => {
  const workRoot = tempDir();
  const repo = path.join(workRoot, 'KubeCoder');
  fs.mkdirSync(repo);
  fs.rmSync(repo, { recursive: true });

  const written = writeExampleManifest(repo);
  assert.strictEqual(written.outcome, 'failed');
  assert.strictEqual(written.path, path.join(repo, '.kubecoder', 'project.yaml'));
  assert.match(written.reason, /does not exist/);
  assert.match(writeFailureMessage(written), /could not create/);
  assert.deepStrictEqual(fs.readdirSync(workRoot), []);
});

// The same guard over the file case, reached the way the host reaches it: the accept arm
// writes nothing and hands back a report rather than an ENOTDIR from deep inside the mkdir.
test('reports a repo path that is a regular file instead of writing into it', async () => {
  const workRoot = tempDir();
  const repo = path.join(workRoot, 'KubeCoder');
  fs.writeFileSync(repo, 'not a repository');
  const report = missingManifestReport(repo, 'build');

  const written = await followManifestOffer(Promise.resolve(report.button), report, repo);
  assert.ok(written, 'the accepted offer reported nothing');
  assert.strictEqual(written.outcome, 'failed');
  assert.match(written.reason, /is not a directory/);
  assert.strictEqual(fs.readFileSync(repo, 'utf8'), 'not a repository');
});

// The same unreadable path on the write arm, and the boundary the outcomes keep: it is a
// `failed` to report, never the `exists` that stands for the wx write's EEXIST alone.
test('reports a repo path it cannot stat instead of writing into it', () => {
  const workRoot = tempDir();
  const repo = path.join(workRoot, 'KubeCoder');
  fs.symlinkSync(repo, repo);

  const written = writeExampleManifest(repo);
  assert.strictEqual(written.outcome, 'failed');
  assert.strictEqual(written.path, path.join(repo, '.kubecoder', 'project.yaml'));
  assert.match(written.reason, /could not be read/);
  assert.match(writeFailureMessage(written), /could not create/);
  assert.deepStrictEqual(fs.readdirSync(workRoot), ['KubeCoder']);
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

// The offer's accept arm, over a stub thenable standing in for the host's.
test('writes the starter manifest when the offer is accepted', async () => {
  const repo = tempDir();
  const report = missingManifestReport(repo, 'build');
  const written = await followManifestOffer(Promise.resolve(report.button), report, repo);
  assert.ok(written, 'the accepted offer reported nothing');
  assert.strictEqual(written.outcome, 'created');
  assert.strictEqual(fs.readFileSync(written.path, 'utf8'), EXAMPLE_MANIFEST);
});

// The decline arm: a Cancel, an Escape and a dismissal all resolve to something that is
// not the button, and none of them may touch the operator's tree.
test('writes nothing when the offer is declined', async () => {
  const repo = tempDir();
  const report = missingManifestReport(repo, 'build');
  for (const choice of [undefined, '', 'Some Other Button']) {
    assert.strictEqual(await followManifestOffer(Promise.resolve(choice), report, repo), null);
  }
  assert.deepStrictEqual(fs.readdirSync(repo), []);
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

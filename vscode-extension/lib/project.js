'use strict';

// The vscode-free half of the `kc project` palette commands (slice 107, R5): where the
// verbs run, whether the repo they run in is set up for them, and the starter manifest
// the absent-manifest offer writes. `node:fs` only — extension.js owns the dialogs and
// the editor.
//
// The absent manifest is the COMMON case, not an edge case: most repos carry no
// `.kubecoder/project.yaml`, so its report is a first-class surface with an offer on it
// rather than a bare failure.

const fs = require('node:fs');
const path = require('node:path');

// The mounted per-env contract, read from the pod-spec env var rather than the literal:
// the env var is what the worker resolves (`worker/internal/config/config.go`), and the
// same default. It carries `repoDirs`, this surface's one input.
const ENV_JSON_ENV_VAR = 'KUBECODER_ENV_JSON';
const DEFAULT_ENV_JSON = '/etc/kubecoder/env.json';

// Resolved relative to the repo root with no upward tree-walk, exactly as `kc project`
// resolves it (worker/internal/projectcli/seams.go DefaultProjectYAML).
const PROJECT_MANIFEST_DIR = '.kubecoder';
const PROJECT_MANIFEST_FILE = 'project.yaml';

// A starter manifest, and honest about it: every line is a comment, so `kc project`
// reads a valid manifest with no components ("An empty (or all-comments) file is a valid,
// componentless manifest" — worker/internal/projectcli/manifest.go parse) and this file
// configures nothing it was not told about. The key set mirrors the schema of record,
// `ProjectManifest` in packages/kubecoder-contracts, which rejects unknown keys.
const EXAMPLE_MANIFEST = `# .kubecoder/project.yaml — this repo's curated build/test/lint entry points, run by
# \`kc project setup|build|test|lint\` and reported by \`kc project list|info\`.
#
# Nothing is configured yet: every line below is commented out, so \`kc project\` reads
# this as a manifest with no components. Uncomment what this repo actually has, and edit
# it — the commands here are placeholders, not a guess at this repo's toolchain.
#
# Each key under \`projects:\` is one build unit. \`root\` is the repo itself; any other key
# is a folder name, which is also that component's working directory (override it with
# \`cwd:\`). A verb takes one command or a list of them, run in file order, fail-fast.
# Unknown keys are rejected, so keep to the keys shown here.
#
# projects:
#   root:
#     description: what this repo is
#     setup: npm ci
#     build: npm run build
#     test: npm test
#     lint: npm run lint
#   backend:
#     setup:
#     - uv sync
#     - uv run alembic upgrade head
#     test: uv run pytest
`;

function causeOf(err) {
  return err && err.message ? err.message : String(err);
}

function resolveEnvJsonPath(env) {
  const configured = env ? env[ENV_JSON_ENV_VAR] : undefined;
  return typeof configured === 'string' && configured.length > 0 ? configured : DEFAULT_ENV_JSON;
}

// The worker's single cwd-normalization rule (config.ResolveLaunchCwd): an absolute entry
// verbatim, anything else joined onto the work root exactly once. `repoDirs` entries are
// bare directory NAMES — the controller derives each as `repo.split("/")[-1]`
// (manifest_reader.py) — so an unjoined entry would resolve against whatever directory the
// extension host happens to sit in.
function resolveRepoDir(workRoot, entry) {
  return path.isAbsolute(entry) ? entry : path.join(workRoot, entry);
}

// The one on-disk question this surface asks about a repo directory: null when a directory
// is really there, a phrase naming what is wrong otherwise. `existsSync` cannot answer it —
// a regular FILE at `/work/<Repo>` passes an existence check and is not a repository. Asked
// again at write time rather than inherited from the plan, because the answer can change
// while the operator reads the offer.
//
// `throwIfNoEntry: false` suppresses only the not-there errors (ENOENT, and on Node 24 the
// ENOTDIR of a path under a regular file — both answered by "does not exist"): a symlink loop
// (ELOOP) or an unsearchable parent (EACCES) still throws, and that is a third answer to the
// same question — not a reason for the palette handler to surface VS Code's generic
// command-failed toast.
function repoDirProblem(dir) {
  let stat;
  try {
    stat = fs.statSync(dir, { throwIfNoEntry: false });
  } catch (err) {
    return dir + ' could not be read (' + causeOf(err) + ')';
  }
  if (stat === undefined) {
    return dir + ' does not exist';
  }
  if (!stat.isDirectory()) {
    return dir + ' is not a directory';
  }
  return null;
}

// The env's primary repo: `repoDirs[0]` joined onto the work root, and only if that
// directory is really there. That the first entry is the primary repo holds by
// construction — the controller composes `repo_dirs` as the primary entry plus the
// manifest's extras (podcomposer.py).
//
// `repoDirs` is absent from the minimal legal env.json, so its absence is a reported
// outcome rather than a crash or an invented fallback directory: with no primary repo
// there is no directory these commands could honestly run in.
//
// The on-disk check is load-bearing: it keeps the create-offer from being reached at all
// when there is no repository directory to write inside — the offer's own re-check
// (writeExampleManifest) is what keeps its recursive mkdir from CREATING one. The
// controller's clone is guarded on `(dest/".git").is_dir()` alone (gitclient.py), so a
// `/work/<Repo>` that exists non-empty without a `.git` takes the clone branch, `git
// clone` refuses it, and bring-up never deletes (D045/D090) — no later `kc env restart`
// heals that.
function resolvePrimaryRepoDir(env, workRoot) {
  const source = resolveEnvJsonPath(env);

  let raw;
  try {
    raw = fs.readFileSync(source, 'utf8');
  } catch (err) {
    return {
      outcome: 'unresolved',
      reason: 'the environment manifest ' + source + ' could not be read (' + causeOf(err) + ')',
    };
  }

  let decoded;
  try {
    decoded = JSON.parse(raw);
  } catch (err) {
    return {
      outcome: 'unresolved',
      reason: 'the environment manifest ' + source + ' is not valid JSON (' + causeOf(err) + ')',
    };
  }

  const dirs = decoded ? decoded.repoDirs : undefined;
  const first = Array.isArray(dirs) ? dirs[0] : undefined;
  if (typeof first !== 'string' || first === '') {
    return {
      outcome: 'unresolved',
      reason:
        'the environment manifest ' + source + ' names no repoDirs, so this environment has no primary repository',
    };
  }

  const dir = resolveRepoDir(workRoot, first);
  const problem = repoDirProblem(dir);
  if (problem !== null) {
    return {
      outcome: 'unresolved',
      reason: 'the environment manifest ' + source + ' names "' + first + '", but ' + problem,
    };
  }

  return { outcome: 'ok', dir };
}

function projectManifestPath(repoDir) {
  return path.join(repoDir, PROJECT_MANIFEST_DIR, PROJECT_MANIFEST_FILE);
}

// The precondition, checked at every invocation and cached nowhere: a manifest that
// appears after the extension host started needs no detection because nothing was
// remembered.
function projectManifestExists(repoDir) {
  return fs.existsSync(projectManifestPath(repoDir));
}

// What one palette verb does when it is invoked: run in the primary repo, offer the
// starter manifest, or report that there is no repo to run in. The guard set is the spec's
// (lib/commands.js), mirroring the verbs' own exit codes: the five that exit 1 on an absent
// manifest are guarded, `info` reports that state itself and runs ungated.
function planProjectCommand(spec, env, workRoot) {
  const resolved = resolvePrimaryRepoDir(env, workRoot);
  if (resolved.outcome !== 'ok') {
    return { action: 'unresolved', reason: resolved.reason };
  }
  if (spec.guarded && !projectManifestExists(resolved.dir)) {
    return { action: 'offer', dir: resolved.dir };
  }
  return { action: 'run', dir: resolved.dir };
}

// Write the starter manifest. `wx` is load-bearing: a manifest that appeared between the
// precondition check and the operator accepting the offer is opened, never overwritten —
// this offer creates a starting point, it does not replace a real manifest.
//
// The repo directory is re-checked here for the same reason, in the other direction: the
// mkdir below is recursive, so a repo directory that went away while the offer stood would
// be CREATED by it, and nothing heals that (see resolvePrimaryRepoDir). It is reported
// instead.
//
// The mkdir has its OWN catch because a recursive mkdir over a path that is a regular file
// also raises EEXIST, and that one means "`.kubecoder` is not a directory", not "the
// manifest is already there".
function writeExampleManifest(repoDir) {
  const target = projectManifestPath(repoDir);
  const problem = repoDirProblem(repoDir);
  if (problem !== null) {
    return { outcome: 'failed', path: target, reason: problem };
  }
  try {
    fs.mkdirSync(path.dirname(target), { recursive: true });
  } catch (err) {
    return { outcome: 'failed', path: target, reason: causeOf(err) };
  }
  try {
    fs.writeFileSync(target, EXAMPLE_MANIFEST, { flag: 'wx' });
  } catch (err) {
    if (err && err.code === 'EEXIST') {
      return { outcome: 'exists', path: target };
    }
    return { outcome: 'failed', path: target, reason: causeOf(err) };
  }
  return { outcome: 'created', path: target };
}

// The offer's follow-up, owning BOTH of its arms — the button press writes the starter
// manifest, and every other choice (Cancel, an Escape, a dismissal) writes nothing and
// yields null. Keeping the decline arm here is what puts it under `node --test`; the
// host's thenable crosses the seam as itself, the way followNotification takes it
// (docs/module-split.md).
function followManifestOffer(thenable, report, repoDir) {
  return Promise.resolve(thenable).then((choice) =>
    choice === report.button ? writeExampleManifest(repoDir) : null
  );
}

// The absent-manifest report and its offer. It names the file it wants and the verb that
// wanted it, so the notification alone says what to do next.
function missingManifestReport(repoDir, verb) {
  return {
    message:
      'KubeCoder: this project is not set up — ' +
      projectManifestPath(repoDir) +
      ' does not exist, so "kc project ' +
      verb +
      '" has nothing to run. Create one now?',
    button: 'Create project.yaml',
  };
}

// The no-primary-repo report: the same shape, minus the offer — there is no directory to
// create the manifest in.
function unresolvedReport(reason) {
  return {
    message: "KubeCoder: cannot locate this environment's primary repository — " + reason + '.',
  };
}

function writeFailureMessage(written) {
  return 'KubeCoder: could not create ' + written.path + ' — ' + written.reason + '.';
}

module.exports = {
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
};

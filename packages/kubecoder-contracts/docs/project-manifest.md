# The project build-unit manifest (`project.yaml`)

`.kubecoder/project.yaml` (D148) is the curated, author-facing file naming a repo's **stable
build/test/lint/setup entry points**. It lives beside `.kubecoder/config.yaml`. `project.py` models
only the slice of it the controller's project list reads; the file's full schema belongs to the
worker's Go reader, and the operator manual's `reference/project-yaml.md` documents it.

## Why it is a separate file from `config.yaml`

The two files own crisply different concerns:

- **`config.yaml`** (`Manifest`) owns the environment's **shape** — extra repos, apt packages,
  secrets, toolchain sidecars. It is **controller-parsed** at every (re)constitution.
- **`project.yaml`** owns **project automation** — how to set up, build, test and lint the repo's
  build units. It has two readers:
  - The **worker** Go binary reads all of it, for everything that runs a verb
    (`worker/internal/projectcli/manifest.go`). The cwd-bound `kc project` CLI reads exactly one
    manifest at the process cwd, with no tree-walk and no controller or k8s contact. The env-wide
    fan-out behind the controller's `POST /environments/{envId}/projects/{verb}` proxy (D152) reads
    every repo's manifest. The pod-start setup walk reads each configured checkout's manifest
    in-process and runs its `setup` verb (D263).
  - The **controller** parses it with `ProjectManifest` to answer
    `GET /environments/{envId}/projects`, the env's project list, in every env status. It reads
    each listed repo's file off the ZFS share, and no pod is involved.

One `project.yaml` per repo, not one per sub-project: these are holistic, cross-component entry points
run in a defined order, which makes them inherently a repo-level concern, and one well-known path is
discoverable.

## What the model holds

- **`ProjectManifest`** — the `projects:` map keyed by component name. Neither `projects` nor a
  `root` entry is required; a null `projects:` is no components.
- **`ProjectComponent`** — one component, as a listing row reads it. A null component is one with
  no fields.
  - `description` — a human summary. On `root` it is the repo's own description.
  - `cwd` — the working-directory override, stored verbatim. Absent means the reader defaults it to
    the component key — the folder name, with `root` resolving to the repo root.

Both models are `extra="ignore"`. The verbs, `jenkins`, `autopatch` and any key nothing knows are
neither kept nor checked here: a file the listing reads can still be one `kc` refuses, and the
refusal comes when a verb runs. The listing validates only the fields it reads, so nothing else in
the file can fail `list_projects` for the whole env while `kc` accepts it.

## Outside the worker Go-codegen closure

`ProjectManifest` is not in `ROOT_MODELS` and is not emitted into `worker/internal/contracts/`
([go-codegen.md](go-codegen.md)). The worker reads **YAML** with its own strict decoder, scalar-or-
sequence verbs included, so a generated JSON-tagged struct would buy it nothing. No code import
crosses the boundary and no gate compares the two readers; they agree on what this model reads —
the component keys, `description` and `cwd` — and the controller's `_ProjectYamlLoader` reads the
bytes the way `yaml.v3` does. See
[changing-a-model.md](changing-a-model.md#the-one-consumer-no-gate-covers).

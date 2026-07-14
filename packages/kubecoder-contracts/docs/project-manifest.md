# The project build-unit manifest (`project.yaml`)

`project.py` is the schema of record for `.kubecoder/project.yaml` (D148) — the curated,
author-facing file that names a repo's **stable build/test/lint/setup entry points**. It is a
non-HTTP contract, modelled on `manifest.py` (`ManifestBase`, `extra="forbid"`, plain-lowercase
YAML keys), and lives beside `.kubecoder/config.yaml`.

## Why it is a separate file from `config.yaml`

The two files own crisply different concerns:

- **`config.yaml`** (`Manifest`) owns the environment's **shape** — extra repos, apt packages,
  secrets, toolchain sidecars. It is **controller-parsed** at (re)constitution.
- **`project.yaml`** (`ProjectManifest`) owns **project automation** — how to set up, build, test,
  and lint the repo's build units. It is **`kc`-parsed** (the worker Go binary): the CLI seat is
  pure-local, cwd-bound, with no controller or k8s contact. Since slice 076 the same parser is also
  reached **remotely** — the worker's env-wide fan-out (`internal/projects`) behind the controller's
  `GET/POST /environments/{envId}/projects[/{verb}]` proxy (D152) reads every repo's manifest, so the
  file has a second, cwd-independent reader. It is still never controller-*parsed*.

A single `project.yaml` per repo (not one per sub-project) is chosen for discoverability and
because these are holistic, cross-component entry points run in a defined order — inherently a
repo-level concern. The recommended convergence — `config.yaml`'s `setup:` becoming
`["kc project setup"]` so setup has one source of truth — is documentation only and owned by the
worker task (slice 074, WK-07); no `Manifest` change accompanies it.

## Schema

- **`ProjectManifest`** — top level: a `projects:` map keyed by component name, plus an optional
  `autopatch:` block. Lenient — neither `projects` nor a `root` entry is required.
- **`ProjectComponent`** — one build unit. `root` is the reserved key meaning the repo itself;
  every other key is a folder name (e.g. `frontend`, `backend`).
  - `setup` / `build` / `test` / `lint` — each accepts a **scalar string or a sequence of
    strings**, normalized to an ordered `list[str]` (empty when absent or YAML-null). Statements
    run in file order; a component with no statements for a verb is the worker's skip case, not an
    error.
  - `description` — human summary (the MCP `list_projects` tool consumes it). On `root` it
    is the repo's own description.
  - `cwd` — optional working-directory override. **`cwd` is the single canonical key** (matching
    `Manifest.cwd`); there is deliberately no `path` synonym. Absent means the reader defaults it
    to the component key — the folder name — with `root` resolving to the repo root; the contract
    stores it verbatim and does not resolve the default (it does not know the key).
  - `jenkins` — the pipeline name. Repo-level on `root` (a repo has one Jenkinsfile); a rare
    per-component override is permitted elsewhere.
- **`Autopatch`** — the `autopatch:` block, today carrying only `cycle` (a cadence like `2w`:
  a positive integer + a unit `h/d/w/m/y`, validated at parse). It is **reserved for the
  out-of-scope Ansible CronJob scheduler and read by nothing in this package** — defined now so the
  opt-in + cadence travel with the repo and avoid a later rename.

Unknown keys are rejected everywhere (`extra="forbid"`), never silently dropped.

## Deliberately outside the worker Go-codegen closure

Unlike the surface-③ wire shapes, `ProjectManifest` is **not** in `ROOT_MODELS` and is **not**
projected to `worker/internal/contracts/` (see [go-codegen.md](go-codegen.md)). Two reasons:

1. The `str | list[str]` verb union serializes to a 2-branch `anyOf`, which the codegen's
   `collapse_nullables` normalization pass **raises** on — the model cannot project as authored.
2. Even a normalized `list[str]` struct would carry only JSON tags, but `kc` reads **YAML**; the
   generated Go would buy the worker nothing.

The worker therefore **hand-writes its own Go mirror** with scalar-or-sequence YAML unmarshaling
(slice 074, task 02). There is no code import across the boundary: the two languages agree only by
this pinned key set, and **this pydantic model is the schema of record** the Go reader mirrors.
Because the model is outside the closure, `worker/internal/contracts/` needs no regeneration and
the contracts CI drift gate is unaffected.

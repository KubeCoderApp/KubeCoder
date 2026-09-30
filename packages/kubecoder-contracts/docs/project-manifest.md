# The project build-unit manifest (`project.yaml`)

`project.py` is the schema of record for `.kubecoder/project.yaml` (D148) — the curated, author-facing
file naming a repo's **stable build/test/lint/setup entry points**. It is a non-HTTP contract modelled
on `manifest.py` (`ManifestBase`, `extra="forbid"`, plain lowercase YAML keys) and lives beside
`.kubecoder/config.yaml`.

## Why it is a separate file from `config.yaml`

The two files own crisply different concerns:

- **`config.yaml`** (`Manifest`) owns the environment's **shape** — extra repos, apt packages,
  secrets, toolchain sidecars. It is **controller-parsed** at every (re)constitution.
- **`project.yaml`** (`ProjectManifest`) owns **project automation** — how to set up, build, test and
  lint the repo's build units. It has two readers:
  - The **controller** parses it with this model to answer
    `GET /environments/{envId}/projects`, the env's project list, in every env status. It reads
    each listed repo's file off the ZFS share, and no pod is involved.
  - The **worker** Go binary reads it for everything that runs a verb. The cwd-bound `kc project`
    CLI reads exactly one manifest at the process cwd, with no tree-walk and no controller or k8s
    contact. The env-wide fan-out behind the controller's
    `POST /environments/{envId}/projects/{verb}` proxy (D152) reads every repo's manifest. The
    pod-start setup walk reads each configured checkout's manifest in-process and runs its `setup`
    verb (D263).

One `project.yaml` per repo, not one per sub-project: these are holistic, cross-component entry points
run in a defined order, which makes them inherently a repo-level concern, and one well-known path is
discoverable.

## Schema

- **`ProjectManifest`** — a `projects:` map keyed by component name, plus an optional `autopatch:`
  block. Lenient: neither `projects` nor a `root` entry is required.
- **`ProjectComponent`** — one build unit. `root` is the reserved key meaning the repo itself; every
  other key is a folder name (`frontend`, `backend`).
  - `setup` / `build` / `test` / `lint` — each accepts a **scalar string or a sequence of strings**,
    normalized to an ordered `list[str]` (empty when absent or YAML-null). Statements run in file
    order; a component with no statements for a verb is the worker's skip case, not an error.
  - `description` — a human summary, consumed by the MCP `list_projects` tool. On `root` it is the
    repo's own description.
  - `cwd` — an optional working-directory override. **`cwd` is the single canonical key**, matching
    `Manifest.cwd`; there is deliberately no `path` synonym. Absent means the reader defaults it to
    the component key — the folder name, with `root` resolving to the repo root. The contract stores
    it verbatim and does not resolve that default, because it does not know the key.
  - `jenkins` — the pipeline name. Repo-level on `root`, since a repo has one Jenkinsfile; a rare
    per-component override is permitted elsewhere.
- **`Autopatch`** — the `autopatch:` block, today carrying only `cycle` (a cadence like `2w`: a
  positive integer plus a unit `h/d/w/m/y`, validated at parse). It is **reserved for the
  out-of-scope Ansible CronJob scheduler and read by nothing** — not here, not in the worker, which
  parses it only so an unknown key still fails. It is defined now so the opt-in and cadence travel
  with the repo and avoid a later rename.

Unknown keys are rejected everywhere (`extra="forbid"`), never silently dropped.

## Deliberately outside the worker Go-codegen closure

Unlike the surface-③ wire shapes — including `project_command.py`'s remote-command views, which *do*
project — `ProjectManifest` is not in `ROOT_MODELS` and is not emitted into
`worker/internal/contracts/` ([go-codegen.md](go-codegen.md)). Two reasons:

1. The `str | list[str]` verb union serializes to a two-branch `anyOf`, which the codegen's
   `collapse_nullables` pass **raises** on. The model cannot project as authored.
2. Even a normalized `list[str]` struct would carry only JSON tags, and `kc` reads **YAML** — the
   generated Go would buy the worker nothing.

So the worker **hand-writes its own Go mirror** with scalar-or-sequence YAML unmarshaling. No code
import crosses the boundary: the two languages agree only by this pinned key set, and **this pydantic
model is the schema of record** the Go reader mirrors. Because the model is outside the closure, no
regeneration is needed and the drift gate is unaffected — which also means the gate will not catch a
key you change here and forget there. The controller's project list reads the file with this model
and `kc project` with the Go mirror, so a key changed in one and not the other makes the two accept
different files. See
[changing-a-model.md](changing-a-model.md#the-one-consumer-no-gate-covers).

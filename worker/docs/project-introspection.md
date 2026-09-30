# `kc project list` and `kc project info`

The two verbs that introspect `.kubecoder/project.yaml` without running anything. The runner itself,
its manifest schema and its exit codes are in [project.md](project.md).

`kc project list` and `kc project info` read the same manifest but never run anything — they are
whole-repo introspection, so they take **no** `--project` and **no** `-v/--verbose`. The flags are
per execution-verb, so `kc project list --project x`, `kc project list -v`, and `kc project info -v` are
cobra unknown-flag errors: each **prints** its `Error: …` line plus that command's usage block to
**stderr** and exits 2 (never a silent exit — see
[cli-exit-codes.md](cli-exit-codes.md#no-rejection-is-ever-silent)). A stray positional (`kc project list
strayarg`) is the same shape, via `Args: cobra.NoArgs`.
They reuse the shared reader (`Load`), the parsed `Manifest`, and `ResolveCwd` — no re-parsing.

- **`list` — the component-keyed primitive (WK-08).** One row per component in `projects:` file
  order: name, its **effective cwd** (the resolved path the runner would use, via `ResolveCwd` — so
  `list` and the execution verbs agree on where each component runs), and its description. This is
  the "which sub-projects exist" answer — the component names the execution verbs accept, as
  positionals or `--project` values — and, per repo, the components the MCP `list_projects` tool
  reports, which the controller reads from the same file
  ([project-list.md](../../controller/docs/surfaces/project-list.md)).

  ```
  root        /work/KubeCoder             the KubeCoder monorepo
  controller  /work/KubeCoder/controller  FastAPI control plane
  worker      /work/KubeCoder/worker      in-pod Go agent
  ```

  **`--output=json`** swaps the human columns for a machine-readable **array of `{name, cwd,
  description}`** objects — one per component in `projects:` file order, `cwd` the same **effective**
  `ResolveCwd` value the columns show, `description` verbatim (empty string when absent). It mirrors
  `kc session status --output=json`'s convention (two-space-indented JSON, absent flag ⇒ the human
  columns above); an **empty** manifest emits `[]` (exit 0), and an **absent** manifest keeps `list`'s
  loud non-zero error (WK-14 parity — never `[]`). Because `kc project list` is pure-local, this JSON
  is a **local CLI format, not a documented wire surface** (no `api/*.md` contract). It is `list`-only:
  `info` has no `--output`.

  ```json
  [
    {
      "name": "root",
      "cwd": "/work/KubeCoder",
      "description": "the KubeCoder monorepo"
    }
  ]
  ```

- **`info` — the token-lean, verb-keyed front door (WK-09).** The **inverse** of `list`: a one-line
  header naming the repo (its directory basename), then one line per verb (`setup`/`build`/`test`/
  `lint`) naming the components that implement it — a component "implements" a verb when it declares
  at least one statement for it. A verb no component implements is **omitted**. It is deliberately
  spare — no usage prose, no flag docs — so an in-pod agent learns what automation a repo exposes in
  one glance, without a manual, without `--help`, and without opening `project.yaml`.

  ```
  KubeCoder project build and test automation:

  - setup: root
  - build: controller, worker
  - test:  controller, worker
  - lint:  controller, worker
  ```

`list` answers "what components are there"; `info` answers "what automation each exposes" — they
complement, they do not overlap.

## Absent / malformed manifest

The two introspection verbs deliberately diverge from each other on an **absent**
`.kubecoder/project.yaml` — the single operator decision that pins their contracts:

- **`info` is the sole exit-0-on-absent verb (WK-10).** An absent manifest is a normal informational
  outcome: `info` prints a plain "this project is not set up" line naming the directory it searched
  to **stdout** and exits **0**, so an agent can tell "no automation configured for this repo" apart
  from "the command is broken". It is the message the execution verbs and `list`
  point the reader at.
- **`list` fails loudly like the execution verbs (WK-14).** An absent manifest is a clear, non-zero
  error on **stderr** (the same "not set up … found in <dir> … run `kc project info`" wording the
  execution verbs use), exit **1** — NOT `info`'s exit-0 case. **`--output=json` does not change
  this**: the error paths are identical across formats (an absent manifest is never `[]`); only the
  success and empty renders differ.
- A **malformed** manifest is a loud, non-zero error (exit **1**) for **both** verbs, distinct from
  the absent case — the shared strict-decode error path.

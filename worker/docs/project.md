# kc project — the curated build/test/lint/setup runner

`kc project` runs a repo's **curated automation** — the stable `setup`/`build`/`test`/`lint` entry
points declared in `.kubecoder/project.yaml` (D148). It is the introspection-and-execution half of
the autonomous-maintenance toolset (slice 074): an agent (or a human, or CI) asked to "build the
project" runs `kc project build` instead of digging around and doing something plausible, and a
green `kc project build && kc project test` is a curated, deterministic "safe to push" signal. It is
a foreground CLI mode of the worker binary (see [binary-modes.md](binary-modes.md)).

Since slice 076 the same runner is also exposed **remotely** on surface ③ (`GET /projects`,
`POST /projects/{verb}`) so the north MCP adapter can list an env's projects and run its automation
without an interactive session; the daemon fans this single-repo, cwd-bound core out over the env's
repos. See [api/surface-3.md](api/surface-3.md#the-remote-project-command-surface-slice-076).

## Pure-local, like cexec

`kc project` reads a local file and runs subprocesses — **no worker daemon, controller, or
Kubernetes contact.** This is the same daemon-free shape `cexec` uses for its local
tool-activation read ([cexec.md](cexec.md)): the reader, the runner, and the working directory are
injectable seams on `Deps` (`internal/projectcli`), so the execution logic is unit-tested with fakes
and the production wiring (`NewDeps`, `seams.go`) is the only code that touches the real filesystem.
The payoff is that `kc project build` behaves identically whether run by a human, an agent, CI, or
the env's advisory-setup runner.

## The manifest and where it lives

The manifest is `.kubecoder/project.yaml`, resolved **relative to the process working directory with
no upward tree-walk** — `kc project` runs in-pod with the cwd at the repo root, so the file sits at
`<repo>/.kubecoder/project.yaml`, beside `config.yaml`. `KUBECODER_PROJECT_YAML` overrides the path
for dev/test (mirroring cexec's `KUBECODER_TOOL_ACTIVATION_JSON` and config's `KUBECODER_ENV_JSON`).

Its shape is the schema of record in `packages/kubecoder-contracts` (`ProjectManifest`, see
`docs/project-manifest.md` there). `kc` **hand-writes its own Go mirror** of that schema
(`internal/projectcli/manifest.go`) rather than consuming generated contracts: the `str | list[str]`
verb union has no faithful Go-codegen projection, so the model is deliberately kept outside the
worker Go-codegen closure and there is no code import across the language boundary — the two agree
only by a pinned key set (crucially `cwd`, **not** `path`). The Go reader strict-decodes the file
(`gopkg.in/yaml.v3` with `KnownFields(true)`): unknown keys are rejected at every level, and each
verb field accepts a bare string (one statement) or a list of strings (many, in file order).

```yaml
projects:
  root:                 # the repo itself; carries repo-level description + jenkins
    setup: poetry install --no-interaction
  frontend:             # = folder name (its default cwd)
    setup: pnpm install --frozen-lockfile
    build: pnpm build-fast
    test: pnpm exec playwright test
    lint: pnpm lint
  backend:
    setup:
    - poetry install --no-interaction
    - poetry run cli prepare
    test: poetry run pytest .
```

## The execution verbs

`kc project setup|build|test|lint [--project NAME]... [-v]` runs, for the chosen verb, each selected
component's statements **in file order, in sequence, fail-fast** (WK-02): the first statement that
exits non-zero stops the whole run and `kc project` exits non-zero — no later statement or component
runs. Each statement runs through the shared subprocess seam (`internal/exec`, `Shell:true`) in the
component's resolved working directory.

- **Component cwd.** A component's `cwd` is stored verbatim; the runner resolves the default — `root`
  is the repo root, every other key is a same-named subfolder, and an explicit `cwd` wins (absolute
  verbatim, else joined under the repo root).
- **Selection (`--project`).** `--project NAME` selects a subset; it is repeatable **and** accepts a
  comma-list (`--project backend` and `--project frontend,backend` both work), the effective
  selection being their union (WK-06). Omitting it runs **all** components. The selected subset
  always runs in file order, not selection order. An unknown component name is a clear usage-style
  error raised before any statement runs. The flag is registered **per verb**, not on the `project`
  parent, so `kc project list --project x` is a cobra unknown-flag error: it **prints**
  `Error: unknown flag: --project` plus `list`'s usage block to stderr and exits 2.
- **Skips (WK-03).** A selected component with no statements for the verb (e.g. `root` has no
  `build`) is a one-line skip note, not a status line and not a failure.

### Terse init.d-style output

Output is deliberately spare — the primary consumer is an agent, so token count matters (WK-04). One
status line per statement, ending `[  OK  ]` or `[FAILED]`; **on success the command's output is
discarded**, on failure the `[FAILED]` line is printed, that command's captured output is dumped, and
the run stops. Nothing else is emitted on the success path — the CLI never logs (D155,
[binary-modes.md](binary-modes.md#d155--slog-is-the-daemons-channel-the-kc-cli-emits-no-slog)).

**Marker alignment.** On a terminal the markers are column-aligned init.d-style: the tag is padded
out so its closing `]` lands **one column short of the right edge** (a single space follows it), which
puts every marker in the same column whatever the statement's length. The width is the **real terminal
width**, read **once at construction** (`NewDeps` → `term.GetSize` on stdout) — there is **no resize
handling**, and the renderer itself never touches a terminal: the width arrives as a `Deps.Width` seam,
so the layout is unit-testable with fakes.

```
backend: poetry install --no-interaction    [  OK  ] 
backend: poetry run pytest --co -q          [FAILED] 
<output of the failed command>
```

**No usable width ⇒ the fixed-gap fallback**, byte-for-byte the pre-alignment layout: a fixed
four-space gap between the statement and the tag, no trailing space. This is what a pipe, a redirect,
a capture buffer, and the remote `/projects` fan-out get (its `Deps` carries no width **by
construction**, so the wire transcript can never become terminal-width-dependent — see
[api/surface-3.md](api/surface-3.md#the-remote-project-command-surface-slice-076)). The same fallback
catches a statement too long to fit the width and a degenerate width: the padding is never negative
and the statement is **never truncated** — the marker simply runs past the right edge and wraps.

```
backend: poetry install --no-interaction    [  OK  ]
backend: poetry run pytest --co -q    [FAILED]
<output of the failed command>
```

`-v`/`--verbose` additionally streams every command's raw output (passing ones too). It is a
**debugging aid and discouraged** — it defeats the terse, token-lean default (WK-05).

## The introspection verbs

`kc project list` and `kc project info` read the same manifest but never run anything — they are
whole-repo introspection, so they take **no** `--project` and **no** `-v/--verbose`. The flags are
per execution-verb, so `kc project list --project x`, `kc project list -v`, and `kc project info -v` are
cobra unknown-flag errors: each **prints** its `Error: …` line plus that command's usage block to
**stderr** and exits 2 (never a silent exit — see
[binary-modes.md](binary-modes.md#no-rejection-is-ever-silent)). A stray positional (`kc project list
strayarg`) is the same shape, via `Args: cobra.NoArgs`.
They reuse the shared reader (`Load`), the parsed `Manifest`, and `ResolveCwd` — no re-parsing.

- **`list` — the component-keyed primitive (WK-08).** One row per component in `projects:` file
  order: name, its **effective cwd** (the resolved path the runner would use, via `ResolveCwd` — so
  `list` and the execution verbs agree on where each component runs), and its description. This is
  the "which sub-projects exist" answer — the accepted `--project` values elsewhere (e.g. `kc
  session --project`) and the input the MCP `list_projects` tool surfaces.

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
  one glance, without a manual, without `--help`, and without opening `project.yaml`. This is what
  the per-env CLAUDE.md preamble points the agent at.

  ```
  KubeCoder project build and test automation:

  - setup: root
  - build: controller, worker
  - test:  controller, worker
  - lint:  controller, worker
  ```

`list` answers "what components are there"; `info` answers "what automation each exposes" — they
complement, they do not overlap.

### Absent / malformed manifest

The two introspection verbs deliberately diverge from each other on an **absent**
`.kubecoder/project.yaml` — the single operator decision that pins their contracts:

- **`info` is the sole exit-0-on-absent verb (WK-10).** An absent manifest is a normal informational
  outcome: `info` prints a plain "this project is not set up — no build/test automation is
  configured" line to **stdout** and exits **0**, so an agent can tell "no automation configured for
  this repo" apart from "the command is broken". It is the message the execution verbs and `list`
  point the reader at.
- **`list` fails loudly like the execution verbs (WK-14).** An absent manifest is a clear, non-zero
  error on **stderr** (the same "not set up … run `kc project info`" wording the execution verbs
  use), exit **1** — NOT `info`'s exit-0 case. **`--output=json` does not change this**: the error
  paths are identical across formats (an absent manifest is never `[]`); only the success and empty
  renders differ.
- A **malformed** manifest is a loud, non-zero error (exit **1**) for **both** verbs, distinct from
  the absent case — the shared strict-decode error path.

## The config.yaml ↔ project.yaml boundary

The two `.kubecoder/` files own crisply different concerns, and that separation is the whole
justification for two files:

- **`config.yaml`** (`Manifest`) owns the environment's **shape** — extra repos, apt `packages`,
  secrets, toolchain sidecars. It is **controller-parsed** at (re)constitution.
- **`project.yaml`** (`ProjectManifest`) owns **project automation** — how to set up, build, test,
  and lint the repo's build units. It is **`kc`-parsed**, pure-local.

Because of this, build/test/lint does **not** belong in `config.yaml`. The recommended convergence is
to let `config.yaml`'s `setup:` become simply `["kc project setup"]`, so setup has one source of
truth: `kc` is already on the dev-container PATH, and the manifest's `setup:` runs arbitrary shell
(advisory, non-gating), so the worker shells `kc project setup` → reads `project.yaml` → runs every
component's setup. **This is a documentation recommendation only — there is no code change to
`config.yaml`/`Manifest`** (WK-07).

## Exit codes

`kc project` owns its exit codes from inside `RunE` (via the shared `exit` seam), so only cobra's own
usage errors reach the generic usage-2 path (see [binary-modes.md](binary-modes.md)):

- **0** — every selected component's statements succeeded (including an all-skips run).
- **1** — the first statement to exit non-zero (fail-fast); an **absent** `.kubecoder/project.yaml`
  (the project is not set up — the message points at `kc project info`); or a **malformed**
  `project.yaml` (invalid YAML, an unknown key, a wrong-shaped verb field). The absent and malformed
  messages are distinct.
- **2** — a bad flag or stray argument (a cobra usage error: it **prints** the `Error: …` line plus that
  command's usage block to stderr — no `kc project` rejection is ever silent), or an unknown component
  named in `--project` (the runner's own usage-style message, raised before any statement runs, with no
  usage block).

The introspection verbs share this map with **one deliberate exception**: `info` exits **0** on an
absent manifest (its "not set up" report is a normal outcome, WK-10), whereas `list` exits **1** on
an absent manifest like the execution verbs (WK-14). Both exit **1** on a malformed manifest and
**2** on a bad flag / stray argument (e.g. `kc project list --project x`, which prints
`Error: unknown flag: --project` and `list`'s usage block).

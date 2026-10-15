# kc project — the curated build/test/lint/setup runner

`kc project` runs a repo's **curated automation** — the stable `setup`/`build`/`test`/`lint` entry
points declared in `.kubecoder/project.yaml` (D148). It is the introspection-and-execution half of
the autonomous-maintenance toolset: an agent (or a human, or CI) asked to "build the
project" runs `kc project build` instead of digging around and doing something plausible, and a
green `kc project build && kc project test` is a curated, deterministic "safe to push" signal. It is
a foreground CLI mode of the worker binary (see [binary-modes.md](binary-modes.md)).

A window attached to the pod reaches the same verbs without typing them: KubeCoder's VS Code
extension puts one palette entry on each, run in the env's primary repo as a VS Code task
([vscode-extension/docs/palette-commands.md](../../vscode-extension/docs/palette-commands.md)). It is
this CLI they run — a process in one of that window's terminals, not the remote surface below.

The same runner is also exposed **remotely** on surface ③ (`POST /projects/{verb}`) so the north
MCP adapter can run an env's automation without an interactive session; the daemon fans this
single-repo, cwd-bound core out over the env's repos. See
[api/surface-3.md](api/surface-3.md#the-remote-project-command-surface). The env's project *list*
is not the worker's: the controller reads each repo's manifest off the share itself
([controller/docs/surfaces/project-list.md](../../controller/docs/surfaces/project-list.md)).

## Pure-local, like cexec

`kc project` reads a local file and runs subprocesses — **no worker daemon, controller, or
Kubernetes contact.** This is the same daemon-free shape `cexec` uses for its local
tool-activation read ([cexec.md](cexec.md)): the reader, the runner, and the working directory are
injectable seams on `Deps` (`internal/projectcli`), so the execution logic is unit-tested with fakes
and the production wiring (`NewDeps`, `seams.go`) is the only code that touches the real filesystem.
The payoff is that a verb behaves identically whether a human, an agent, CI or — for `setup` — the
worker's own pod-start walk runs it, the walk driving this same runner in-process
([setup/advisory.md](setup/advisory.md)).

## The manifest and where it lives

The manifest is `.kubecoder/project.yaml`, resolved **relative to the process working directory with
no upward tree-walk** — `kc project` runs in-pod with the cwd at the repo root, so the file sits at
`<repo>/.kubecoder/project.yaml`, beside `config.yaml`. `KUBECODER_PROJECT_YAML` overrides the path
for dev/test (mirroring cexec's `KUBECODER_TOOL_ACTIVATION_JSON` and config's `KUBECODER_ENV_JSON`).

`kc`'s hand-written reader (`internal/projectcli/manifest.go`) is the file's full schema. The
controller reads the file too, to list an env's projects, with the contracts' `ProjectManifest`
(`packages/kubecoder-contracts/docs/project-manifest.md`), which holds only each component's key,
`description` and `cwd` and ignores every other key. There is no code import across the language
boundary and no generated Go for it: the two agree on those three by hand. The Go reader
strict-decodes the file (`gopkg.in/yaml.v3` with `KnownFields(true)`): unknown keys are rejected at every level, and each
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

`kc project setup|build|test|lint [COMPONENT]... [--project NAME]... [-v]` runs, for the chosen verb,
each selected component's statements **in file order, in sequence**. What a failing statement ends
is the verb's own answer (D262): **`setup` and `build` stop there** — their statements are ordered,
install then build, so everything after a failure would run against a broken tree — while **`test` and `lint` run every
remaining statement**, of that component and of every later one, because their statements are
independent checks whose results are all wanted. Either way a run with any failed statement exits
non-zero. `ContinuesAfterFailure(verb)` is the single place that answer is made: the statement loop
here and the remote fan-out's repo loop
([api/surface-3.md](api/surface-3.md#the-remote-project-command-surface)) both read it, because a
level that stops early under-counts the same way. All four verbs come from **one constructor**, so
anything set there lands on four commands at once.

Each statement runs through the shared subprocess seam in the component's resolved working directory,
and two properties of that seam matter to a manifest author: statements run under **`sh -c`, not
bash**, so a bashism in `project.yaml` will break; and they run with **the calling process's own
environment** — `kc project` and the remote fan-out pass none of their own, so a statement sees what
the shell (or the daemon) that invoked it had. The one caller that pins an environment is the
worker's pod-start walk over the env's checkouts, which runs the statements with `HOME` set to the
env's home ([setup/advisory.md](setup/advisory.md)).

- **Component cwd.** A component's `cwd` is stored verbatim; the runner resolves the default — `root`
  is the repo root, every other key is a same-named subfolder, and an explicit `cwd` wins (absolute
  verbatim, else joined under the repo root).
- **Selection (positionals and `--project`).** Component names select a subset, as positional
  arguments (one name each) or through `--project NAME`, which is repeatable **and** accepts a
  comma-list (`--project backend` and `--project frontend,backend` both work); the effective
  selection is the union of all of them (WK-06). Naming none runs **all** components. The selected
  subset always runs in file order, not selection order. An unknown name, by either route, is one
  usage-style error — `kc project: unknown component(s): X (known: …)` — raised before any statement
  runs, so cobra rejects no positional on these four verbs. The flag is registered **per verb**, not
  on the `project` parent, so `kc project list --project x` is a cobra unknown-flag error: it
  **prints** `Error: unknown flag: --project` plus `list`'s usage block to stderr and exits 2.
- **Skips (WK-03).** A selected component with no statements for the verb (e.g. `root` has no
  `build`) is a one-line skip note, not a status line and not a failure; the exit code comes from the
  components that ran.
- **Nothing ran exits 3 (D276).** When **every** selected component skips, `build`, `test` and
  `lint` exit **3** (`ExitNothingRan`), with the skip lines still printed: nothing was checked, which
  is neither a pass nor a failure. An exit 0 there reads as a pass to any caller that gates on the
  code; 3 is not 0, so a caller that does not know it fails loudly, and it is neither 1 nor 2, so one
  that does can tell it from a red run or a usage error. No flag turns it on or off. `setup` exits 0,
  its nothing-to-do run staying a success for the pod-start walk that shares this runner.
  `ReportsNothingRan(verb)` is that one answer, read here and by the remote fan-out, where a repo
  that ran nothing counts like a skipped component and the result carries `nothingRan`
  ([api/surface-3.md](api/surface-3.md#the-remote-project-command-surface)). An absent manifest is
  exit 1, not 3: standing in the wrong directory is red.
- **Output (WK-04/05).** The terse init.d status line each statement prints, its two layouts, the
  colour seam, the success tail, the run log and the `-v` escape hatch:
  [project-output.md](project-output.md).

## The stale-setup warning

A pull that moves a dependency manifest leaves what `setup` installed behind the code, and the next
`test` fails on a missing module or entry point although the code is fine. So the runner stamps a
component when its `setup` statements all pass, and `test` compares against that stamp before the
component's statements run (`internal/projectcli/setupstamp.go`):

- **What is watched.** `pyproject.toml`, `poetry.lock` and `uv.lock` in the component's resolved
  cwd. The stamp is one sha256sum-format line per file present, kept at
  `<repo>/.git/kubecoder-setup-<component>.sha256` beside the walk's setup lock, so it never shows in
  the working tree. A passing setup with none of the files present removes the stamp.
- **What `test` does.** When a file was edited, added or removed since the stamp, `test` prints one
  line on the error sink naming the files and the `kc project setup <component>` to run, then runs
  the statements as always: the warning never changes the exit code, and it never runs setup itself,
  which can be slow or start services.
- **When it stays silent.** No stamp means nothing to compare against — a component with no passing
  setup since the check shipped, a component with no `setup`, and a checkout whose `.git` is not a
  directory, where nothing is written. A failed setup leaves the previous stamp in place, so `test`
  keeps comparing against the last setup that passed. A clean run costs reading the watched files.
- **Every caller gets it.** The stamp and the check live in the shared statement loop, so the CLI,
  the remote fan-out and the pod-start walk all stamp, and the fan-out's `test` transcript carries
  the warning too. The walk running setup at every pod start is what makes the stamp current after a
  cold start.

## The introspection verbs

`kc project list` and `kc project info` read the manifest and run nothing. What each prints, their
JSON shape, and how both treat an absent or malformed manifest:
[project-introspection.md](project-introspection.md).

## The config.yaml ↔ project.yaml boundary

The two `.kubecoder/` files own crisply different concerns, and that separation is the whole
justification for two files:

- **`config.yaml`** (`Manifest`) owns the environment's **shape** — extra repos, apt `packages`,
  secrets, toolchain sidecars. It is **controller-parsed** at (re)constitution.
- **`project.yaml`** owns **project automation** — how to set up, build, test,
  and lint the repo's build units. It is **`kc`-parsed**, pure-local, for everything that runs a
  verb; the controller parses it too, only to list an env's projects.

Because of this, build/test/lint does **not** belong in `config.yaml`, and setup needs no bridge
between the two files: at pod start the worker runs the project setup itself, in every configured
checkout that carries a manifest, as its own advisory step ahead of the env's `setup:` lines (D263,
[setup/advisory.md](setup/advisory.md)). `config.yaml`'s `setup:` carries only what `project.yaml`
does not, and **no `config.yaml`/`Manifest` key exists for any of it** (WK-07).

## Exit codes

`kc project` owns its exit codes from inside `RunE` (via the shared `exit` seam), so only cobra's own
usage errors reach the generic usage-2 path (see [binary-modes.md](binary-modes.md)):

- **0** — the selected components' statements succeeded (for `setup`, an all-skips run too).
- **1** — a statement exited non-zero (the first one for `setup`/`build`, any one for
  `test`/`lint`); an **absent** `.kubecoder/project.yaml` (the project is not set up — the message
  names the working directory it looked in and points at `kc project info`); or a **malformed**
  `project.yaml` (invalid YAML, an unknown key, a wrong-shaped verb field). The absent and malformed
  messages are distinct.
- **2** — a bad flag (a cobra usage error: it **prints** the `Error: …` line plus that command's usage
  block to stderr — no `kc project` rejection is ever silent), or an unknown component named
  positionally or in `--project` (the runner's own usage-style message, raised before any statement
  runs, with no usage block).
- **3** — `build`, `test` or `lint` ran no statement: every selected component skipped.

The introspection verbs share codes 0 to 2 with **one deliberate exception**: `info` exits **0** on
an absent manifest (its "not set up" report is a normal outcome, WK-10), whereas `list` exits **1** on
an absent manifest like the execution verbs (WK-14). Both exit **1** on a malformed manifest and
**2** on a bad flag / stray argument (e.g. `kc project list --project x`, which prints
`Error: unknown flag: --project` and `list`'s usage block).

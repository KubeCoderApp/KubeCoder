# `.kubecoder/project.yaml`

`.kubecoder/project.yaml` names a repository's **curated entry points**: how to set it up, build it,
test it, lint it — one set per build unit. It exists so that "build the project" has a definite
answer. An agent asked to build runs [`kc project build`](cli/kc-project-build.md) and gets *your*
build, not a plausible guess at one; a green `kc project build && kc project test` is a signal you
can trust.

It is read **as it stands, every time it is used** — building the pod never reads it: editing it
takes effect on the next run, and there is nothing to apply and nothing to restart. Unlike
`config.yaml`, the environment does not have to be rebuilt for a change here to count.

## Which file do you want?

| | [`.kubecoder/config.yaml`](config-yaml.md) | `.kubecoder/project.yaml` |
| --- | --- | --- |
| Owns | the environment's **shape** | the project's **automation** |
| Read by | the **controller**, when it builds the pod | **`kc`** in the pod, the remote project surface, and the pod itself at start (below) |
| Holds | repos, profile, services, tools, secrets, ports | `setup` / `build` / `test` / `lint` per component |
| A change takes effect | when the pod is rebuilt (mostly) | on the next run |

## Who reads it

Three consumers, and the first two disagree about one thing — which repository they look in:

**1. `kc project`, in a shell inside the pod.** It reads `.kubecoder/project.yaml` **relative to the
directory you are standing in**, and it does **not** search upwards:

```sh
cd /work/myapp         && kc project list  # reads /work/myapp/.kubecoder/project.yaml
cd /work/other-repo    && kc project list  # reads other-repo's file — a different project
cd /work/myapp/backend && kc project list  # FAILS: there is no project.yaml here, and it
                                           # does not look in the repository above
```

So from a shell, **where you stand decides which file runs** — and standing one folder too deep is
an error, not a quiet fallback; the error names the directory it looked in. Stand in the repository
root.

VS Code's [KubeCoder commands](../behavior/tunnel.md#the-kubecoder-commands) are this same reader with
the standing done for you: `F1` → *KubeCoder: Build Project* and its siblings run `kc project` in the
environment's **own** repository — the one `.kubecoder/config.yaml` was taken from — whatever folder
the editor has open, and with no component selection.

**2. The remote project surface** — how an agent *outside* the environment (via KubeCoder's MCP
tools: `list_projects`, `build_project`, `test_project`, `lint_project`, `setup_project`) lists and
runs your automation without shelling in. This one is **not** cwd-bound: it walks **every**
repository in the environment, reads each one's `project.yaml`, and runs the verb in each. Components
are addressed by name across the whole environment — and when two repositories declare the same name
(a `root` each, say), the listing names the repository each one came from, so they stay tellable
apart.

Two consequences:

- A component you can only reach by `cd`-ing to its repository from a shell is reachable **by name**
  from the remote surface, across every repository at once.
- A `project.yaml` the listing cannot read in *any* repository of the environment fails the whole
  env-wide listing — not just that repository's: a file that is not valid YAML, or a `projects:`,
  `description` or `cwd` of the wrong shape. The listing does not check the rest of the file — a
  misspelled verb or an unknown key lists fine and fails when you run a verb.

The listing answers whether or not the environment is running; running the verbs needs it running.
Which repositories it reads depends on that:

- **A running environment** — the repositories its pod was started with, the same ones the verbs
  run in. A repository you add to [`repos:`](config-yaml.md#repos) joins the list with the restart
  that checks it out.
- **An environment that is not running** — the repositories `config.yaml` lists as it stands now.
  When that file is invalid, or the environment is in [recovery mode](../behavior/recovery-mode.md),
  only the primary repository.

A repository with no checkout to read contributes nothing to the list.

**3. The environment itself, at pod start.** It runs the `setup` verb — and only that one — in the
primary repository and in every extra [`repos:`](config-yaml.md#repos) checkout that has a
`project.yaml`, each one its own step in the environment's setup status. See
[Using both files together](#using-both-files-together).

In every case: one file per repository, beside `config.yaml`, at `<repo>/.kubecoder/project.yaml`.
Sub-projects inside a repository are *components* in that one file — never files of their own.

## An annotated example

```yaml
projects:                    # the build units, keyed by component name
  root:                      # `root` is the reserved key: the repository itself
    description: The acme web app — a pnpm frontend and a poetry backend.
    jenkins: acme-web        # the repo's Jenkins pipeline name
    setup: pnpm install --frozen-lockfile     # a single statement: a bare string

  frontend:                  # any other key is a folder name — and its default working directory
    description: React UI
    build: pnpm build
    test: pnpm exec playwright test
    lint: pnpm lint

  backend:
    description: FastAPI service
    cwd: services/api        # override the default working directory (default would be ./backend)
    setup:                   # several statements: a list, run in this order
      - poetry install --no-interaction
      - poetry run cli prepare
    build: poetry run cli build
    test: poetry run pytest .
    lint: poetry run ruff check .

autopatch:                   # reserved: parsed, but nothing reads it today
  cycle: 2w
```

Everything is optional. An empty file is a valid (component-less) manifest.

## `projects:` — the components

A map, keyed by **component name**:

- **`root`** is reserved: it means the repository itself, and its working directory is the
  repository root. Repo-level `description` and `jenkins` belong here.
- **Every other key is a folder name** — `frontend`, `backend`, `docs` — and that folder is the
  component's working directory unless `cwd` says otherwise.

The **order of the keys in the file is load-bearing**: components run, and are listed, in file
order. A repository does not have to declare `root` — a repo that is only sub-projects can declare
only those.

The component names are what the four execution verbs —
[`kc project build`](cli/kc-project-build.md), `setup`, `test`, `lint` — take, as arguments or through
`--project`, and what [`kc project list`](cli/kc-project-list.md) reports.

### `setup` / `build` / `test` / `lint`

The four verbs. Each is either **a single string** or **a list of strings**:

```yaml
setup: poetry install --no-interaction     # one statement

setup:                                     # several, in order
  - poetry install --no-interaction
  - poetry run cli prepare
```

- Each statement is a **shell command line**, run in the component's working directory.
- Statements run **in file order, one at a time**. What a failing one does depends on the verb:
  `setup` and `build` stop there — no later statement, and no later component, runs — while `test` and
  `lint` carry on and run every statement you declared. Either way the run exits non-zero if anything
  failed.
- A verb a component does not declare is a **skip**, not a failure: `root` with no `build` is
  perfectly normal, and `kc project build` just notes it and moves on; the exit code comes from the
  components that did run. When **nothing** ran — every selected component skipped — `build`, `test`
  and `lint` exit **3**, which is neither a pass nor a failure, so an empty run never reads as a green
  one. `setup` exits 0.

Running them:

```sh
kc project build                              # every component, in file order
kc project test backend                       # one component
kc project lint frontend backend              # several
kc project lint --project frontend,backend    # the same, as a flag
```

The output is deliberately terse — one status line per statement, `[  OK  ]` or `[FAILED]`; under a
passing one the last five lines of its output, indented (`--tail N` changes the count, `--tail 0`
prints none); and on failure that command's whole output — so a `test` or `lint` run that carries on
past a failure prints each failing command's output in turn. Every run also writes **all** of its
output to a log file under `/tmp/kc/project/`, each command's status line under its output and the
run's exit status at the end, and names it in its first line and again in its last —
`full output: <path>` — so you can read what a command printed, and how the run ended, without
running it again. Each status line names its command before the command runs, so a run killed
mid-command — by `timeout`, or a tool's time limit — still shows the log's path and the command it
was in. The directory keeps the newest 20 runs, of every verb and every session in the environment,
and removes older ones. On a colour-capable terminal the two markers are **coloured**, green and
red. Nothing else moves with the colour: the marker sits in the same column either way,
and without it the line is exactly the text it always was. KubeCoder makes no colour decision of
its own here — it follows the usual terminal conventions, so `NO_COLOR` turns colour off everywhere,
`TERM=dumb` counts as no colour, and `CLICOLOR_FORCE` turns it on even where the output is not a
terminal. The transcript the [remote project tools](../using/automation.md#the-tools) hand back is
plain text regardless, whatever the environment sets, and carries neither the tails nor the log's
path. Full flag reference:
[`kc project`](cli/kc-project.md).

**`test` warns when setup is stale.** Each time a component's `setup` passes, KubeCoder records the
state of `pyproject.toml`, `poetry.lock` and `uv.lock` in that component's working directory. Before
`kc project test` runs a component's statements, it checks them again, and if any changed since —
after a pull, say — it prints one line naming them:

```text
kc project: backend: uv.lock changed since the last `kc project setup`; run `kc project setup backend` if a module or entry point is missing
```

It only warns: the tests run as always and the exit code is theirs, and setup is left to you, since
it can be slow or start services. The setup an environment start runs records the same way. The record is kept in the repository's `.git` directory, never in the working tree; a
component that has never had a passing setup, or has no `setup`, gets no warning.

#### A system package a tool container lacks

[`packages:`](config-yaml.md#packages) installs into the dev container only, so a system package a
[tool container](config-yaml.md#tools) lacks is installed here, by `setup`, through `kc cexec`:

```yaml
projects:
  root:
    setup:
      - kc cexec <tool> sudo apt-get update
      - kc cexec <tool> sudo apt-get install -y <package>
```

This needs the tool's image to let its user run `apt-get` through `sudo` without a password;
`kc cexec <tool> sudo -n -l` lists what that user may run. The package lands in the container, not
in `/work`, so it lasts as long as that container does: pod start runs `setup` on every start, which
installs it again, and a tool container that restarts on its own comes back without it until the
environment is restarted ([a tool container restarted](../behavior/lifecycle.md#errors-and-warnings)).

### `cwd`

Overrides the component's working directory.

- Absent (the normal case) → the **component key**: `root` is the repository root, `frontend` is
  `<repo>/frontend`.
- A relative path → joined onto the repository root.
- An absolute path → used verbatim.

`cwd` is the only spelling; there is no `path` synonym, and writing one is an error.
[`kc project list`](cli/kc-project-list.md) prints each component's **effective** working directory,
which is the directory the verbs will actually run in — so if you are unsure, ask it.

### `description`

A one-line human summary of the component. It is not decoration: it is what
[`kc project list`](cli/kc-project-list.md) shows **and** what the remote project listing hands an
agent that is choosing which project to work in — often the only thing it knows about your
components. On `root`, it is the repository's own description.

### `jenkins`

The name of the component's Jenkins pipeline. A repository has one Jenkinsfile, so this normally
lives on `root`; a per-component override is allowed but rare.

**Nothing reads it today** — like `autopatch:` below, it is parsed and carried with the repository,
but no KubeCoder command acts on it. Declaring it hooks nothing up; it records the pipeline's name
where the rest of the repository's automation is described.

## `autopatch:`

```yaml
autopatch:
  cycle: 2w
```

The auto-patch opt-in, carried **with the repository** so it travels with it. `cycle` is a cadence: a
positive integer plus a unit — `h`, `d`, `w`, `m`, `y` (`2w` = every two weeks).

**Nothing acts on it.** No KubeCoder command reads the value, and `kc` does **not** check the
cadence's format either: a nonsense `cycle:` value is accepted in silence. Declaring the block is
harmless — it is a real, strictly-parsed key, not a typo — but it schedules nothing. Write it in the
documented form regardless.

The block is still parsed strictly, like the rest of the file — an unknown key *inside* `autopatch:`
is an error.

## Validation and failure modes

The file is parsed **strictly**:

- **An unknown key is an error, at every level.** `path:` instead of `cwd:`, a misspelled verb, a
  stray top-level key — all fail the file loudly. Nothing is silently ignored.
- A verb must be a **string or a list of strings**. A mapping, or a list with a non-string in it, is
  an error.
- An **empty file is valid** — a manifest with no components.

What the commands do about it:

| Situation | `kc project info` | `kc project list` | `setup` / `build` / `test` / `lint` |
| --- | --- | --- | --- |
| **No `project.yaml`** | prints *"not set up"*, exits **0** | fails loudly, exit **1** | fail loudly, exit **1** |
| **Malformed `project.yaml`** | fails, exit **1** | fails, exit **1** | fail, exit **1** |
| Unknown component name | — | — | usage error, exit **2**, before anything runs |
| No statement ran | — | — | `build` / `test` / `lint` exit **3**; `setup` exits **0** |

[`kc project info`](cli/kc-project-info.md) is the deliberate exception: an absent manifest is a
normal answer ("this repository has no curated automation"), not an error — so it is the safe thing
for an agent to run first. Every *"not set up"* message names the directory it looked in.

### Starting one from VS Code

Run one of the [KubeCoder project commands](../behavior/tunnel.md#the-kubecoder-commands) in a
repository that has no `project.yaml` and you get that same "not set up" answer as a notification —
with a **Create project.yaml** button on it. Press it and KubeCoder writes a starter file at
`.kubecoder/project.yaml` and opens it in the editor. Dismiss the notification instead, any way you
like, and nothing is written.

The starter file is **entirely comments**: an annotated skeleton of the keys on this page, with every
line commented out. That is deliberate — it configures nothing and guesses nothing about your
toolchain, so `kc project` reads it as a valid manifest with no components until you uncomment and
edit. And if a `project.yaml` turned up in the meantime, pressing the button **opens** it rather than
overwriting it. If the repository directory itself went away while the notification stood — or is
there but unreadable — the press says so and writes nothing: the offer writes *inside* a repository,
and never creates one.

*KubeCoder: Project Info* never shows the offer: it is the verb that reports the absent manifest
itself.

## Using both files together

Pod start runs `project.yaml`'s `setup` for you — in the primary repository and in every extra
[`repos:`](config-yaml.md#repos) checkout that has a `project.yaml`, each one its own step in the
environment's setup status. So setup has exactly one definition, and it lives here:

```yaml
# .kubecoder/project.yaml
projects:
  root:
    setup: uv sync --all-packages
```

A fresh pod and an agent running `kc project setup` after a pull do the same thing. `config.yaml`'s
[`setup:`](config-yaml.md#setup) is for the rest — anything a project's own setup does not cover —
and it needs no `kc project setup` line of its own.

A failing project setup does not fail the environment: it comes up anyway, and the step is reported
in the environment's setup status with a
[warning](../behavior/lifecycle.md#errors-and-warnings) naming the command that failed — for a
checkout's own setup, `cd /work/<checkout> && kc project setup`, so you can tell which checkout it
was.

Pod start runs each checkout's setup only once the environment's GitHub credential is in place, so a
setup that fetches a private dependency over git can use it — when
[`capabilities.github`](config-yaml.md#capabilitiesgithub) grants one.

A [`shared: true`](config-yaml.md#repos) repository is one checkout that every environment of the
project mounts, so environments starting at the same time take turns at its setup. Each one runs the
whole setup in its turn; one that arrives while another is running it waits for that one to finish,
and its step shows as running meanwhile. It waits up to 30 minutes — past that, its step fails with
none of the setup run.

# `.kubecoder/config.yaml`

`.kubecoder/config.yaml` describes **the environment**: which branch is checked out, which extra
repositories come along, which catalog services and tool sidecars run alongside your code, which
ports are exposed, what the agent is allowed to reach, and what it is told about the place it is
running in.

It lives in the repository the environment was created from, at
`<repo>/.kubecoder/config.yaml`. KubeCoder's **controller** reads it — from the checkout on disk,
every time it builds or rebuilds the pod.

## Which file do you want?

Two files, two concerns. Getting this wrong is the most common first mistake:

| | `.kubecoder/config.yaml` | [`.kubecoder/project.yaml`](project-yaml.md) |
| --- | --- | --- |
| Owns | the environment's **shape** | the project's **automation** |
| Read by | the **controller**, when it builds the pod | **`kc`** in the pod — and the [remote project surface](project-yaml.md#the-two-readers) |
| Holds | repos, profile, services, tools, secrets, ports | `setup` / `build` / `test` / `lint` per component |
| A change takes effect | when the pod is rebuilt (mostly) | on the next run |

Build and test commands do **not** belong in `config.yaml`. The one bridge between the two is
`setup:` — see [Using both files together](#using-both-files-together).

## You do not have to write one

If the repository has no `.kubecoder/config.yaml`, the controller **writes a default one into the
checkout** the first time it brings the environment up: launch in the repository's own directory,
the deployment's default profile, the deployment's default GitHub level, nothing else. A missing
file is never an error — the environment just comes up plain.

That file is in your checkout, so commit it and edit from there.

The same default configuration stands in when KubeCoder **refuses** a file you did write — see
[validation](#validation-and-where-the-errors-show-up). It is only composed from in that case, never
written over: the file you have to fix stays exactly as you left it.

## When an edit takes effect

This is the half of the file that is not visible in the keys, and the half that surprises people.
An edit to `config.yaml` does **not** reach a running environment by itself — something has to
apply it, and *what* applies it depends on the key.

Four classes. Every key below says which one it is in.

### 1. A sync applies it, no restart

[`kc env sync`](cli/kc-env-sync.md) (or **Sync** in Telegram) applies these to a running environment
without recreating the pod:

- a **new entry under `repos:`** whose checkout is not on disk yet — sync clones it;
- **`sslOffload`** on a port that already exists — the HTTPS front door is a change to the edge, not
  to the pod.

**With one catch: a `safe-sync` — the default, and the Telegram *Sync* button — refuses outright if
*any* class-2 change below is also pending.** It applies nothing at all in that case: no clone, no
front door. So these land straight away only when nothing restart-forcing is waiting alongside them;
otherwise use `partial-sync` (applies these, leaves the rest) or `full-sync` (applies everything and
restarts).

Sync never pulls, never deletes, never switches branches. See [Syncing an
environment](../behavior/sync.md).

### 2. It forces a pod restart, and sync tells you so

`profile`, `services`, `ports`, `secrets`, `capabilities.github`, `capabilities.kubeDevWrite`,
`capabilities.kubePrdWrite`, `tools`, `env`, `homeOverlays`, `imageBuilder`, and any change to the
set of `repos:` entries marked `shared: true`. These change the *composition* of the pod, so the pod
has to be recreated.

A `safe-sync` **refuses** and names what is waiting; `partial-sync` applies the rest and reports
these as *left unapplied*; `full-sync` applies them and restarts the pod. Your working tree survives
the restart. The full rules: [the twelve changes that force a
restart](../behavior/sync.md#the-twelve-changes-that-force-a-restart).

Two of those entries are **not wholesale** — the restart check looks at less of them than you might
expect, and the keys it does not look at fall into class 3 below:

- **`tools`** — adding or removing a tool always forces a restart, but four of a tool's own keys do
  not. See [`tools`](#tools).
- **`ports`** — a port added, removed, renamed or renumbered forces a restart, but only a port's
  *name and number* are compared. See [`ports`](#ports).

### 3. It is read when the pod is **built** — and no sync will tell you

`setup`, `packages`, `preamble`, `cwd`, `codeTunnel.autoStart` — plus, on an **existing** tool,
`shmSize`, `activationWrapper`, `instructions` and a selector's `expose`; and, on an **existing**
port, `type`.

These are not part of the comparison that decides whether a restart is needed, so **a `safe-sync`
after editing one of them reports a clean, successful sync and changes nothing.** It is not lying —
no restart is *needed* — but it is not what you wanted either.

To apply them, rebuild the pod: **`full-sync`** (*Sync + restart* in Telegram), or a
[Stop](../behavior/lifecycle.md#stop) followed by a [Start](../behavior/lifecycle.md#start).

### 4. Only a fresh clone follows it

`ref` (and a `repos:` entry's own `ref`). An existing checkout is **never** moved onto another
branch — not by a sync, not by a restart. Only a *fresh* clone follows `ref`: a brand-new
environment, or a [Reset](../behavior/lifecycle.md#reset). In a running environment, switch the
branch yourself with `git`.

## An annotated example

Every key the file has, in one valid file. Nothing here is required — an empty file is a valid
`config.yaml`.

```yaml
# The branch the environment checks out on a FRESH clone. The repo decides its own branch;
# an existing checkout is never moved onto it. Absent = the repo's default branch.
ref: main

# Where a Claude session starts, and where `setup:` runs. Relative to /work.
# Absent = the repository's own directory name, which is usually what you want.
cwd: myapp

# The environment profile: the dev container's image and its CPU/memory limits.
# `<...>` names below are PLACEHOLDERS — every one is a name from your own deployment's
# catalog, and each catalog is separate (see "Names that come from the catalog").
# Absent = the deployment's default profile.
profile: <profile-name>

# Extra repositories, cloned into /work/<path> alongside the primary one.
repos:
  - url: https://github.com/acme/shared-lib
    ref: develop            # optional; only a fresh clone follows it
                            # no `path` -> /work/shared-lib, the folder `git clone` would create
  - url: https://github.com/acme/reference-docs
    path: docs              # optional; overrides the derived folder (/work/reference-docs)
    shared: true            # one clone, shared by every environment of this project, mounted in

capabilities:
  github: rw                # none | rw — `rw` projects a GitHub token into the environment
  kubeDevWrite: true        # write access to the dev cluster; absent = the deployment's default
  kubePrdWrite: false       # write access to the prd cluster; absent = the deployment's default

# Catalog services that run alongside your code, as sidecars in the same pod.
services:
  - <service-name>          # bare name: run it, expose nothing
  - use: <other-service>    # selector form: run it AND publish these ports on the env's address
    expose: [9000]

# Tool sidecars you can reach with `kc cexec <name> <command>`.
tools:
  - use: <toolchain-name>   # a curated toolchain from the deployment's TOOLCHAIN catalog
    expose: [9323]          # optional, like a service
  - name: pdf-tools         # an inline, repo-private tool sidecar — your name, not a catalog one
    image: ghcr.io/acme/pdf-tools:1.4
    workingDir: /work
    env:
      - name: PDF_CACHE
        value: /tmp/pdf
    resources:              # REQUIRED on an inline tool, and must carry limits.memory
      limits:
        memory: 512Mi
        cpu: "1"
    activationWrapper: ["/opt/pdf/activate"]   # optional argv prefix for every `kc cexec` command
    shmSize: 1Gi                               # optional; bigger /dev/shm (Chromium, Playwright)
    instructions: |
      Renders and inspects PDFs. Run pdftoppm/pdftotext here via `kc cexec pdf-tools …`.

# Give the environment a container-image builder, reachable as `kaniko`. Default false.
imageBuilder: true

# Plain, non-secret environment variables for the dev container. Your deployment's profile may
# already declare some; a name you declare here wins over the profile's value.
env:
  - name: KEYCLOAK_REALM
    value: kensho-dev

# Environment variables projected from the deployment's secret catalog: ENV_VAR: <catalog key>.
secrets:
  MY_API_KEY: <secret-catalog-key>

# apt packages installed into the dev container at pod start, before `setup:`.
packages:
  - libpq-dev

# Shell commands run once at pod start, in `cwd`, after the repositories are checked out.
setup:
  - kc project setup

# The VS Code tunnel. Every environment has one; this block is present only to override the
# profile's default for whether it starts automatically.
codeTunnel:
  autoStart: true

# Free text about the place the agent is running in — surfaced by `kc env describe`,
# not written into the environment's CLAUDE.md.
preamble:
  instructions: |
    This environment runs the acme web app. Its database is on localhost:5432.
    Use `kc project build` and `kc project test` rather than invoking pnpm directly.

# Ports your code listens on, published on the environment's own address.
ports:
  - name: web
    port: 3000
    type: http
    sslOffload: true        # https://web.<env-id>.home, TLS terminated at the edge
  - name: api
    port: 8080
    type: http              # http://<env-id>.home:8080

# Extra directories in the environment's home that survive a pod restart, on top of the
# built-in list. One direct child of the home directory per entry.
homeOverlays:
  - .gradle
  - .m2
```

## Key reference

### `profile`

The **environment profile** — the dev container's image and its CPU/memory limits. A name from the
deployment's [catalog](#names-that-come-from-the-catalog).

- Default: the deployment's default profile.
- The profile also decides whether Claude auto-starts, and supplies the default for whether the
  VS Code tunnel starts with the pod (see [`codeTunnel`](#codetunnel)).
- **A name the catalog does not have does not fail the environment** — it comes up on the *default*
  profile, which means a different image and different limits, with a warning saying so. See
  [a mistyped catalog name](#a-mistyped-catalog-name).
- **Forces a restart.**

### `ref`

The branch the environment's primary repository is checked out at. The repository declares its own
branch here, rather than the person creating the environment picking one.

- Default: the repository's default branch.
- **Only a fresh clone follows it.** A running environment's checkout is never moved.
- A *redirection* file is legitimate: a default branch whose `.kubecoder/config.yaml` contains
  nothing but `ref: some-branch`. On a fresh clone the controller checks that branch out and re-reads
  the real `config.yaml` **from it** — so the branch you develop on owns the environment's shape.

### `cwd`

Where a Claude session starts by default, and the directory `setup:` runs in. **Relative to
`/work`** — a single name (`api`) or a nested path (`services/api`).

- Default: the primary repository's own directory name (`/work/<repo>`).
- **Must be relative and traversal-free.** An absolute value (`/work/api`), a `.` or `..` segment, or
  a blank string is rejected when the file is parsed — the manifest is invalid, by the very same rule
  a `repos:` `path` follows. A nested relative path is fine.
- **Its *value* is read when the pod is built** — a sync will not apply a *changed* `cwd` and will
  not warn. (A *malformed* `cwd` still fails the parse of any operation, a sync included.)
- A session can always be launched somewhere else; see [which directory a new session starts
  in](../behavior/sessions.md#which-directory-a-new-session-starts-in).

### `repos`

Extra repositories checked out alongside the primary one. A list of entries:

| Key | Meaning |
| --- | --- |
| `url` | the clone URL (required) |
| `path` | where it lands: `/work/<path>` (optional — defaults to the folder `git clone <url>` would create) |
| `ref` | the branch to check out — **on a fresh clone only** |
| `shared` | `true` = one clone shared by every environment of this project, *mounted* into the pod (default `false`) |

**Leave `path` out and you get the obvious folder.** The default is the directory `git clone <url>`
would create: the last segment of the URL, with a trailing `/` ignored and a `.git` suffix stripped,
spelled exactly as the URL spells it — `https://github.com/acme/Shared-Lib` lands at
`/work/Shared-Lib`, capitals and all. If the URL has no folder name to give (it is just a host, or it
ends in `/.`, `/..` or `/.git`), the manifest is rejected; the reported detail names the URL and
which `repos:` entry it is — give that entry an explicit `path`.

**Write `path` yourself only when you want a *different* folder — and it must be relative.** What you
write lands verbatim as the folder name, but it has to be a **relative, traversal-free** path: not
absolute, no `.` or `..` segment (a nested `lib/vendor` is fine). A value like `/work`, `a/../b` or
`./Lib` is rejected when the file is parsed — an absolute or traversing path would otherwise clone
outside `/work`. This is the **same rule** as [`cwd`](#cwd); neither key is special. No two entries
may land in the **same folder** either — across shared and ordinary repos, whether written or derived
— and a collision is a parse error too. It is the folder that has to differ, not the spelling: `lib`
and `lib/` land the same place. Capitals do count, so `Lib` and `lib` are two folders.

**And no entry may land on the primary repository's own folder.** `/work/<RepoName>` is where the
environment's *own* repository is checked out — the folder [`cwd`](#cwd) defaults to, and the one
holding the `.kubecoder/config.yaml` you are editing — so a `repos:` entry claiming it is **rejected**,
`shared: true` or not, whether you wrote the `path` or let it derive from the URL. The reported detail
names the path; give that entry a different one. (A folder *inside* it, like `MyRepo/vendor`, is a
different folder and is fine.) This one is checked when the environment is **composed** rather than
when the file is parsed, because it depends on which repository the environment is for — see
[validation](#validation-and-where-the-errors-show-up) for what that changes about where the error
lands.

**What it is cloned with.** An extra repo on **github.com** is cloned with the deployment's own
read-only GitHub token (the same token the primary repo uses). An extra repo on **any other host**
is cloned **anonymously** — so a private repository there cannot be cloned and its clone will fail.

- An **ordinary** entry (`shared` absent or `false`): adding one is picked up by a sync — the missing
  checkout is cloned, no restart needed (class 1: a `safe-sync` does it as long as nothing
  restart-forcing is pending). Removing one changes nothing; the checkout stays on disk.
- A **shared** entry: the clone is made outside `/work` and mounted in, so the *mount set* changes
  and the pod must be recreated. **Adding, removing, or flipping `shared` forces a restart** — which
  means a `safe-sync` **refuses and clones nothing**. A `partial-sync` clones it and then tells you
  the mount is still waiting on the restart; a `full-sync` clones it and restarts, so the mount is
  there when the pod comes back. See [the shared-repo
  wrinkle](../behavior/sync.md#one-wrinkle-a-shared-repo-is-cloned-but-not-yet-there).
- Sync **never pulls** an existing checkout and **never deletes** one.

Use `shared: true` for big read-only reference repositories that every environment of the project
wants and none of them writes.

### `capabilities`

#### `capabilities.github`

`none` | `rw`. `rw` projects a GitHub token into the environment, so `gh` and `git push` work.

- Default: `none` (but the *auto-written* default manifest uses the deployment's configured level).
- **Forces a restart.**

#### `capabilities.kubeDevWrite` / `capabilities.kubePrdWrite`

Write access to the dev / prd Kubernetes cluster, as a **three-state** switch:

- **absent** — inherit the deployment's default (this is the normal case);
- `true` — force the write grant on;
- `false` — force it off, even if the deployment defaults it on.

An environment always gets a **read** kubeconfig; a granted cluster additionally gets a
write-capable one. They arrive as files in `~/.kube`:

| File | When |
| --- | --- |
| `config` | always — the default, used when no `--kubeconfig` flag is passed |
| `config-dev-write` | only with the dev grant in effect |
| `config-prd-write` | only with the prd grant in effect |

A write file is **not** the default and is **not** merged into `KUBECONFIG`: pass it explicitly with
`--kubeconfig`. The environment's own guidance file spells out what each one reaches.

**The `kubectl` binary is a separate matter from the grant.** Your deployment may ship it in the
profile's dev image, or keep the cluster tooling in a toolchain you select with
[`tools:`](#tools). Either way the kubeconfigs are the same files: a tool sidecar shares the
environment's home, so `~/.kube` holds there exactly what it holds in the dev container, and
`kc cexec <toolchain> kubectl --kubeconfig ~/.kube/config-prd-write …` reads the same grant.

**An ungranted cluster's file is absent, not empty.** `~/.kube` is rebuilt with the pod and holds
exactly what was granted, so `ls ~/.kube` answers the question outright and there is no zero-byte
file to mistake for a broken one.

**Forces a restart** — the grant reaches the environment as a file mounted into
the pod, so a running pod cannot take it on: a `safe-sync` refuses and says *the Kubernetes access
changed*, and a `full-sync` applies it.

### `services`

Catalog services — a database, object storage, a message broker, whatever your deployment curates —
that run **as sidecars in your pod**, reachable on `localhost`. Two forms, mixable in one list:

```yaml
services:
  - <service-name>        # bare name
  - use: <other-service>  # selector form
    expose: [9000]        # publish these of its ports on the environment's own address
```

`expose` is what makes a service port reachable from **outside** the pod, on the environment's
address. Inside the pod, a service is on `localhost` whether it is exposed or not.

The names come from the deployment's [catalog](#names-that-come-from-the-catalog). Where the catalog
gives a service a data folder, that data lives in the environment's own storage and survives a
restart (a service the catalog declares no data folder for is ephemeral — its writes go with the
pod). A name the catalog does not have is **dropped**: the environment starts without that sidecar,
its data directory and its ports, and says so on its card ([a mistyped catalog
name](#a-mistyped-catalog-name)). A service you named **correctly** can be dropped the same way, for
a reason that is not in this file at all — see [a service dropped by the
deployment](#a-service-dropped-by-the-deployment).

Listing the **same service twice** — two bare names, or a bare name and a `use:` selector for the
same service — is rejected when the file is parsed. Each `expose` port number must be between **1
and 65535**. **Forces a restart** — both adding/removing a service and changing its `expose` list.

### `tools`

Tool sidecars: extra containers in the same pod, sharing `/work` — shared repositories included —
and the home directory, and ready for [`kc cexec <name> <command>`](cli/kc-cexec.md). This is how a
repository gets a heavyweight toolchain (a browser stack, a compiler, a document renderer) without
bloating the dev image.

You do not give a tool a command to run. KubeCoder replaces the image's own command with the small
agent that serves `kc cexec` for that container — which is both what keeps the container running and
what makes it reachable. That is also why the containers `kc cexec` can reach are exactly your
`tools:` entries: a `services:` sidecar runs its own program and is not a `kc cexec` target.

An entry is **either** a catalog selector **or** an inline tool.

**The selector form** — a curated toolchain from the deployment's
[catalog](#names-that-come-from-the-catalog):

```yaml
tools:
  - use: <toolchain-name>
    expose: [9323]     # optional: publish these of its ports on the environment's address
```

The container is named after `use`, so that is what you pass to `kc cexec`. Toolchains are their own
catalog — a name that exists there is **not** thereby a `profile` or a `services:` name. A `use:` the
catalog does not have is **dropped**: the environment starts without that sidecar, its ports, its
home overlays and its instructions, and says so on its card ([a mistyped catalog
name](#a-mistyped-catalog-name)).

**The inline form** — a tool this repository defines itself:

| Key | Meaning |
| --- | --- |
| `name` | the container name and the `kc cexec` selector. **Required**; must be a DNS label (lowercase letters, digits and `-`, starting and ending alphanumeric, ≤63 chars) |
| `image` | the container image. **Required** |
| `workingDir` | the container's working directory. Default: the image's own |
| `env` | plain `name`/`value` environment variables. No secret references — a tool sidecar gets none |
| `resources` | the raw Kubernetes resources block. **Required**, and it **must** carry `limits.memory` |
| `activationWrapper` | an argv prefix prepended to every command `kc cexec` runs in this tool (e.g. an activation script inside the image). Absent = none |
| `shmSize` | the size of the tool's `/dev/shm` (e.g. `1Gi`) — Chromium and Playwright outgrow the 64 MB default. Absent = the platform default |
| `instructions` | free text about what this tool is for, surfaced by [`kc env describe`](cli/kc-env-describe.md) (not written into the environment's CLAUDE.md) |

A tool name must be unique among tools **and** must not collide with a service name — they are
containers in one pod.

There is no `command`, `args` or `tty` key. KubeCoder supplies the container command itself, so a
tool needs only `name`, `image` and `resources` to be ready for `kc cexec`. A file still carrying one
of those three keys is **rejected** as an unknown key — delete them.

#### When a `tools:` edit takes effect

`tools` is split across two of the classes above, and the split is not obvious:

**Forces a restart** (class 2 — a sync detects it and tells you): adding or removing a tool, and any
edit to an existing tool's `image`, `workingDir`, `env` or `resources`. These are the parts of a tool
that *are* the pod's container spec, and they are what the restart check compares.

**Read when the pod is built** (class 3 — no sync applies it, and no sync warns): on a tool that
already exists, `shmSize`, `activationWrapper`, `instructions`, and a selector's `expose`. None of
these live on the container spec the restart check compares — `shmSize` is a pod volume,
`activationWrapper` and `instructions` are delivered to the environment separately, and `expose` is a
port on the environment's Service.

So editing **only** one of those four on an existing tool and running a `safe-sync` gives you a
clean, successful sync **that changed nothing** — the same silent no-op as `setup:`. Rebuild the pod
instead: `full-sync` (*Sync + restart*), or Stop then Start.

(Adding a *new* tool that declares them is fine: the tool itself forces the restart, and the rebuild
brings all of its keys with it.)

#### The variables every tool sidecar carries

KubeCoder sets a small block of its own environment variables on each tool sidecar — a catalog
`use:` and an inline tool alike. Kubernetes sets them when the pod is composed, so a process in the
tool holds them however it was started: through `kc cexec`, through a `kubectl exec`, or from the
container's own entrypoint.

| Variable | What it holds |
| --- | --- |
| `KUBECODER_TOOL_NAME` | **this sidecar's own name** — the one you pass to `kc cexec`. The dev container has no counterpart to it |
| `HOME` | the environment's home directory, the same one the dev container uses |
| `KUBECODER_ENVIRONMENT_ID` | the environment's id |
| `KUBECODER_WORK_ROOT` | where the checkouts are: `/work` |
| `KUBECODER_CONTROLLER_URL` | the in-cluster address of the KubeCoder controller |
| `KUBECODER_CONTROL_PORT` | the port KubeCoder's in-pod agent listens on |
| `KUBECODER_CONTROL_TOKEN`, `KUBECODER_ENV_TOKEN` | the platform's own credentials, delivered as Kubernetes secret references — no value is written into your repository or into the pod's spec. The first is the one that reaches that agent; the second travels the other way, to the controller |

`KUBECODER_TOOL_NAME` is the one to reach for. A shell you open with `kc cexec -t frontend bash`
otherwise looks just like a shell in the dev container; putting the name in the prompt, from the tool
image's own login profile, is what tells the two apart:

```sh
PS1='[$KUBECODER_TOOL_NAME] \w\$ '
```

Two things follow from the block being the platform's:

- **It wins over your own `env:`.** A tool's `env:` does not reject the names above the way the dev
  container's [`env`](#env) does — `HOME` as much as a `KUBECODER_` one. The entry is accepted and
  then dropped when the pod is composed, so the platform's value is what the tool sees. Do not name
  one.
- **The image builder has none of it.** The builder sidecar [`imageBuilder`](#imagebuilder) turns on
  is not a tool sidecar at all: it carries no environment variables whatsoever, and nothing of your
  environment is mounted into it.

These are set on the container itself, not carried in by `kc cexec`. What `cexec` mirrors is the
*dev container's* environment, layered on top and minus the `KUBECODER_*` names — the full rule is
on [its own page](cli/kc-cexec.md), and the trap in it is [the caveat
below](#the-cexec-name-caveat-some-names-never-reach-a-tool).

### `imageBuilder`

`true` gives the environment a **container-image builder** — an extra sidecar in the pod, and a
`kaniko` command in the dev container that builds an image against it. Default `false`.

```yaml
imageBuilder: true
```

```sh
kaniko --destination registry:5000/my-app:dev   # build and push
kaniko --no-push                                # build only, to prove the Dockerfile
kaniko -h                                       # the flags it owns, and the ones it refuses
```

The build context defaults to your current directory and the dockerfile to `Dockerfile` inside it;
`--context <dir>` and `--dockerfile <path>` override either. Every other flag goes to the kaniko
executor unchanged.

**The builder mounts nothing of your environment** — not `/work`, not your home, not your
kubeconfig. What it builds from is the context directory, which the `kaniko` command tars up and
streams to it. Three things follow, and they are the whole of what is different from building
locally:

- **Everything the Dockerfile reads must live under the context.** A `COPY ../something` has nothing
  to copy from.
- **A `.dockerignore` is worth writing.** The whole context crosses on every build, and the build
  prints what that cost — `Sent 25.4 MiB of context in 7.4s (3.1 MiB compressed)` — so a context that
  has quietly grown is visible rather than just slow. The ignore file is applied to the transfer as
  well as to the build.
- **Flags that write a file in the builder are refused**, with a message saying so: `--tar-path`,
  `--digest-file`, `--image-name-with-digest-file`, `--image-name-tag-with-digest-file` and
  `--oci-layout-path`. Nothing in your environment could read what they write. Push the image, or use
  `--no-push`.

**Builds run one at a time.** A second build waits for the first and gives up after two minutes,
telling you that is what happened; `--timeout <seconds>` waits longer and `--timeout 0` waits
indefinitely.

Two things have to be true for the builder to exist: this key, **and** your deployment carrying an
image builder at all ([`kaniko`](controller-yaml.md#kaniko)). If the deployment has none, the key
still parses and the command tells you the environment has no image builder. Turning the key on or
off changes the pod's containers, so it is a [restart-forcing
change](../behavior/sync.md#the-twelve-changes-that-force-a-restart).

The builder is **not** a toolchain: it is not in the toolchain catalog, `kc catalog` does not list
it, and `kc cexec` cannot reach it. `kaniko` is a command in the dev container, like `kc`.

### `env`

Plain, non-secret environment variables for the dev container — the setup-specific configuration a
project needs that is *not* secret: which Keycloak realm to authenticate against, which endpoint to
call, a feature flag. Every command you run in the environment sees them, and so does every tool
sidecar you reach with [`kc cexec`](cli/kc-cexec.md) — with one caveat about *names*, below.

```yaml
env:
  - name: KEYCLOAK_REALM      # the variable name your code reads
    value: kensho-dev         # the value, written here in plain text
```

**Your deployment may already declare some.** An environment profile can carry a setup-wide `env`
block in the same `{name, value}` shape, authored by whoever deployed KubeCoder (see
[`profiles`](controller-yaml.md#profiles)). The two levels are **merged**: a name declared at only
one of them is present as declared, and on a name declared at both, **the value you write here
wins**. So the profile holds what is true for the whole deployment, and this file overrides it for
the one project that differs.

**Not for secrets.** The value lives in your repository in the clear. There is no `valueFrom` — it
is not a key this block has, so a file that reaches for it is rejected as an unknown key rather than
quietly ignored. Secret material has its own path: [`secrets`](#secrets) projects values from the
deployment's catalog without them ever appearing in your repo.

**Do not name the same variable in both blocks.** The duplicate rule below covers one `env:` block;
nothing checks a name across `env:` and `secrets:`. Declaring it in both is accepted, and *both*
entries are written into the pod's spec — the `secrets:` one last. Which of the two the process then
sees is Kubernetes' to resolve, not something KubeCoder decides, so the file no longer tells you
what the variable holds. Pick one block per name.

**Forces a restart.** Environment variables are baked into the pod's spec, so a running pod cannot
absorb a change in place: adding a variable, removing one, or editing a value all force the pod to
be recreated. [`kc env sync`](cli/kc-env-sync.md) names this class `env`; in Telegram it reads
*environment variables*.

#### Names you cannot use

A name is rejected **when the file is read** — the environment does not start, or the sync fails and
applies nothing. Three rules:

- **It must be a well-formed environment-variable name**: a letter or an underscore, then any mix of
  letters, digits and underscores. Nothing else — no dashes, no dots, no leading digit.
- **It must not be a name the platform owns.** KubeCoder sets its own variables on that container
  and will not let you shadow them: anything starting **`KUBECODER_`** — the only reserved prefix —
  plus these exact names: **`HOME`**, **`PATH`**, **`TZ`**, **`GH_TOKEN`**,
  **`VSCODE_CLI_DATA_DIR`**, **`VSCODE_CLI_USE_FILE_KEYCHAIN`** and
  **`VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT`**. The list is closed and matched exactly: a
  `VSCODE_CLI_` name that is not one of those three is yours to use, and the check is case-sensitive,
  so a lowercase `home` is a different name and is accepted.
- **It must not repeat another name in the same `env:` block.** The file is rejected rather than one
  of the two silently winning.

The same three rules apply to the profile's `env` at the deployment level, where a violation refuses
controller startup instead.

#### The `cexec` name caveat: some names never reach a tool

This one has no error message. When [`kc cexec`](cli/kc-cexec.md) runs a command in a tool sidecar,
it mirrors the dev container's environment into that sidecar — but it **drops a curated set of
names on the way**, silently. The variable is still perfectly present in the dev container; it just
never arrives in the tool.

Dropped **by pattern**, because they collide with Kubernetes' own service-link variables: any name
starting **`KUBERNETES_`**, and any name containing **`_SERVICE_`** or **`_PORT`**. That last one
over-matches ordinary names, and that is the trap:

- `KEYCLOAK_REALM` and `KEYCLOAK_URL` reach everything — the dev container and every tool.
- `KEYCLOAK_PORT` would reach the dev container **and no tool at all**, because its name contains
  `_PORT`. Same family of names, opposite outcome, and nothing warns you.

Dropped **by exact name**, so that a tool image's own toolchain wins over the dev container's:
shell and runtime bookkeeping (`PATH`, `PWD`, `OLDPWD`, `SHLVL`, `_`, `HOSTNAME`), the loader and
per-language module paths (`LD_LIBRARY_PATH`, `LD_PRELOAD`, `PYTHONPATH`, `PYTHONHOME`,
`VIRTUAL_ENV`, `CONDA_PREFIX`, `NODE_OPTIONS`, `NODE_PATH`, `GEM_HOME`, `GEM_PATH`, `PERL5LIB`,
`CLASSPATH`, `PKG_CONFIG_PATH`), and the CA-bundle overrides (`SSL_CERT_FILE`, `SSL_CERT_DIR`,
`REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`, `GIT_SSL_CAINFO`). Several of those
are names you might legitimately want to set — nothing rejects them, they simply do not cross.
`HOME` is deliberately kept.

If a variable has to reach a tool sidecar, **avoid those names**: `_PORT` is the one people hit, and
renaming it (`KEYCLOAK_PORT` → `KEYCLOAK_PORT_NUMBER` is still dropped; `KEYCLOAK_URL` is not) is
the fix.

One more thing decides a value: what crosses is applied to the tool process **before** its login
shell runs, so the tool image's own login profile is sourced *over* it. If that profile assigns a
name you also mirrored, the profile's value is what your command sees.

### `secrets`

Environment variables projected into the dev container from the deployment's **secret catalog**:

```yaml
secrets:
  MY_API_KEY: <secret-catalog-key>    # ENV_VAR_NAME: <catalog key name>
```

The key on the left is the variable name your code sees; the value on the right is a key in the
deployment's [catalog](#names-that-come-from-the-catalog). The secret value itself never appears in
your repository.

A value the catalog does not hold means that one variable is simply **not set** — the environment
starts without it, with a warning on its card ([a mistyped catalog
name](#a-mistyped-catalog-name)). Code that needs the variable fails when you run it, not at
startup.

The **key** on the left must be a valid environment-variable name — a letter or `_`, then letters,
digits and `_`. A key like `1KEY` or `MY-KEY` is rejected when the file is parsed. (There is no
restriction on which names you may use here, unlike [`env`](#env) — a `secrets` key is yours to
choose.)

**Forces a restart.**

### `packages`

apt packages installed into the dev container at pod start (`apt-get update`, then
`apt-get install -y <packages>`), **before** `setup:` runs.

- Default: none — no install runs at all.
- The install is *advisory*: if it fails, the environment still comes up and the failure is reported
  in the environment's setup status.
- **Read when the pod is built** — no sync applies it. Rebuild the pod.

Packages are reinstalled on every pod start, so keep the list short; anything heavy belongs in a
profile image or a tool sidecar.

### `setup`

Shell commands run once at pod start, in `cwd`, as the environment's user, after the repositories
are checked out and `packages:` are installed. They run in order.

- Default: none.
- *Advisory*: a failing command does not fail the environment. The result shows up in the
  environment's setup status, and Claude sessions start regardless.
- **Read when the pod is built** — no sync applies it. This is the trap people hit most: editing
  `setup:` and running a `safe-sync` gives you a clean, successful sync that did nothing. Rebuild the
  pod.

The recommended value is a single line:

```yaml
setup:
  - kc project setup
```

so that setup has exactly one definition — the one in
[`.kubecoder/project.yaml`](project-yaml.md#setup-build-test-lint).

### `codeTunnel`

```yaml
codeTunnel:
  autoStart: false
```

`autoStart` decides whether the [VS Code tunnel](../behavior/tunnel.md) starts with the pod.

- **Block absent** (the normal case) — the **profile** decides, so the answer is your deployment's,
  not this page's. (Profiles commonly start the tunnel with the pod; see
  [the tunnel](../behavior/tunnel.md).)
- **Block present** — your value wins over the profile's, and `autoStart` itself defaults to `true`
  within the block. So the reason to write this block is `autoStart: false`.

Setting it to `false` does not remove the tunnel — every environment has one, and it can still be
started on demand. `autoStart` decides only whether it is already up when the pod comes online.

**Read when the pod is built.**

### `preamble`

```yaml
preamble:
  instructions: |
    Free text.
```

Free text about the environment, surfaced by [`kc env describe`](cli/kc-env-describe.md) — the
per-environment rundown an agent runs to learn where it is. Use it for the things a newcomer would
need to be told: which service is on which port, which commands to prefer, what not to touch. Static
text — no templating, no substitution.

Default: empty. **Read when the pod is built.**

### `ports`

The ports **your own code** listens on (as opposed to a catalog service's ports, which are exposed
via `services[].expose`). Each entry:

| Key | Meaning |
| --- | --- |
| `name` | the port's name. **Required**; a DNS label (lowercase letters, digits and `-`, ≤63 chars), unique among ports. It becomes the hostname when offloaded |
| `port` | the port number your code listens on. **Required** |
| `type` | `http` (default) \| `https` \| `tcp` \| `udp` \| `tcp/udp` |
| `sslOffload` | `true` = terminate TLS at the edge. Only valid on a `http` port. Default `false` |

How the port is reached:

- plain `http` → `http://<env-id>.home:<port>`
- `https` (your app serves its own TLS) → `https://<env-id>.home:<port>`
- `http` + `sslOffload: true` → **`https://<name>.<env-id>.home`**, no port number: the platform
  terminates TLS for that hostname and forwards plain HTTP to your app, which needs no certificate
- `tcp` / `udp` / `tcp/udp` → reachable on `<env-id>.home:<port>`, but not a URL

The port **number** must be between **1 and 65535**. And no two ports may resolve to the **same
Service port** — the same number *and* an overlapping transport. `tcp/udp` counts as both TCP and
UDP on its number, so `tcp/udp: 8080` clashes with `tcp: 8080` or with `udp: 8080`; a plain
`tcp: 8080` and `udp: 8080` on the same number is fine. Either problem is rejected when the file is
parsed.

#### When a `ports:` edit takes effect

Like [`tools`](#tools), `ports` is split across classes — the restart check compares only a port's
**name and number**:

**Forces a restart** (class 2): a port **added, removed, renamed or renumbered**.

**Applied by a sync, without a restart** (class 1): toggling **`sslOffload`** on a port that already
exists — the HTTPS front door is an edge change, not a pod change. (As with every class-1 change, a
`safe-sync` still refuses if something restart-forcing is pending alongside it.)

**Read when the pod is built** (class 3): an existing port's **`type`**. It is not part of the
restart comparison, so a `type`-only edit produces no restart warning — a `safe-sync` reports a
clean, successful sync and the environment's Service is left exactly as it was. Rebuild the pod:
`full-sync`, or Stop then Start.

### `homeOverlays`

Extra directories in the environment's home that are **persisted per environment** — they survive a
pod restart and a Stop → Start, start empty, and belong to this environment alone. Use it for a
package manager's cache or toolchain store that would otherwise be re-downloaded on every pod start:

```yaml
homeOverlays:
  - .gradle
  - .m2
```

**KubeCoder builds in five, and every environment already has them**, so do not declare them:

`.cache`, `.vscode-server`, `.vscode-cli-servers`, `.vscode-remote-containers` and
`.vscode-cli-data`.

That list is deliberately short — it holds only what *every* environment benefits from. **There is
no built-in slot for a language's global-install directory or a package manager's store**: if a
toolchain needs one, the toolchain declares it (below); if your repository needs one, declare it
here. Nothing is persisted by accident.

Everything else in the home is either the [one shared home](../behavior/persistence.md#the-one-home-every-environment-shares)
every environment mounts, or one of the two directories rebuilt with the pod — `~/.local`, which is
image content, and `~/.kube`. The whole picture — and what a Reset keeps — is
[what survives, and what does not](../behavior/persistence.md).

Each entry is a **single direct child** of the home directory: not absolute, no `/`, not `.` or
`..`. Anything else is rejected. Naming one of the five **verbatim** is harmless — the lists are
merged, not duplicated — but naming one with different dotting (`cache` for the built-in `.cache`,
or `local` for the image-backed `.local`) is an error, as are two entries that reduce to the same
name; see [Validation](#validation-and-where-the-errors-show-up).

**`.kube` is reserved too, in every spelling.** KubeCoder builds that directory fresh in each pod
for the [Kubernetes access](#capabilitieskubedevwrite-capabilitieskubeprdwrite) it projects, and it
is not a persistent overlay — so unlike the five above, even the verbatim `.kube` is rejected rather
than merged. `kube` is rejected for the same reason.

**A selected toolchain can contribute overlays too.** A catalog toolchain declares the persistent
home directories it needs on its own entry, and the controller merges three lists — the built-in
one, yours, and every toolchain your `tools:` selects *and the catalog actually has* — deduplicating
across all three. A selector naming a toolchain the catalog does not have is
[dropped](#a-mistyped-catalog-name), and brings no directories with it. So a
toolchain that needs a package-manager cache persisted already brings it, and you do not have to
know which directory that is; see
[`toolchains`](controller-yaml.md#toolchains). The same duplicate rules apply across the merged
set: naming a toolchain's directory verbatim is harmless, naming it differently dotted is not.

**Forces a restart.** Each overlay is a directory mounted over the shared home, and a running pod
cannot pick one up — so adding or removing an entry (yours, or one a selected toolchain brings) is a
change a `safe-sync` refuses on, saying *the home overlays changed*. A `full-sync`, or a Stop then
Start, applies it.

## Names that come from the catalog

Four things in this file are **names, not definitions**, and each is drawn from a **separate**
catalog:

| In the file | Resolved against |
| --- | --- |
| `profile` | the deployment's **profiles** |
| an entry in `services:` | the deployment's **services** |
| a `use:` in `tools:` | the deployment's **toolchains** |
| a **value** in `secrets:` | the deployment's **secret catalog** |

The four namespaces are separate: a name that is a toolchain is not thereby a profile. None of them
is resolved against anything in your repository — they belong to your KubeCoder deployment. That is
what makes them useful: the operator curates each thing once, and every repository selects it by
name.

**This manual cannot list the names**, because they are per-deployment and change without any code
change. From inside an environment, [`kc catalog`](cli/kc-catalog.md) prints your deployment's live
list — the services, toolchains, secret names and profiles you select here (`--output=json` for a
machine-readable form). That is the list to copy names from when authoring this file.

Where those names *come from* depends on which of the four you are after:

- **Profiles, services and toolchains** come from the **controller config** — the chart's
  controller-config values for your deployment, delivered at deploy time.
- **Secret catalog keys** do not. They are the keys of the deployment's catalog Secret, which
  External Secrets Operator materialises from the operator's own secret store — so a key becomes
  usable as soon as it is materialised, with no controller config change and no redeploy.

Either way the operator who deployed KubeCoder owns those, and that is who to ask to *add* a name. The
examples on this page use `<placeholder>` names for exactly that reason: substitute your deployment's.

What the manual *can* tell you is what a catalog entry may say about itself — the schema those
per-deployment names are declared with, and what each key does.
[`controller.yaml` (Helm config)](controller-yaml.md) documents it in full.

A name that is not in its catalog is **not** caught when the file is parsed — it is caught when the
environment is composed, and all four are caught the same way: the environment still starts, without
whatever the name was for, and says so on its card. See [a mistyped catalog
name](#a-mistyped-catalog-name).

## Validation, and where the errors show up

The file is rejected in two places. Start here:

**When the file is parsed:**

- **An unknown key is an error, not a warning.** A typo (`porst:`, `sslOfload:`) fails the whole
  file. There is no key that is silently ignored.
- A tool `name` and a port `name` must be DNS labels; port names must be unique among ports; tool
  names must be unique among tools and must not collide with a service name.
- An inline tool **must** declare `resources`, carrying `limits.memory`.
- An [`env`](#env) entry's `name` must be a well-formed environment-variable name (a letter or `_`,
  then letters, digits and `_`), must not be one the platform owns (anything starting `KUBECODER_`,
  or one of the exact names `HOME`, `PATH`, `TZ`, `GH_TOKEN`, `VSCODE_CLI_DATA_DIR`,
  `VSCODE_CLI_USE_FILE_KEYCHAIN`, `VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT`), and must not repeat
  another `env` name. A platform-owned name is **refused**, not quietly dropped — see [names you
  cannot use](#names-you-cannot-use).
- `shmSize`, when present, must be a positive Kubernetes quantity (`512Mi`, `1Gi`, `1.5Gi`, `2G`).
- `sslOffload: true` is only valid on a `type: http` port.
- `activationWrapper`, when present, must be a non-empty argv whose first element is not blank.
- A `homeOverlays` entry must be a single home-relative directory name (no `/`, not absolute, not
  `.` or `..`).
- A `repos:` `path` and [`cwd`](#cwd) must be **relative and traversal-free** — not absolute, no `.`
  or `..` segment (a nested `lib/vendor` is fine). The same rule applies to both keys.
- No two `repos:` entries may land in the **same directory** — across shared and ordinary repos,
  whether each wrote its `path` or each derived it from the URL. What has to differ is the directory,
  not the spelling: `lib` and `lib/` are the same place, and so are `lib/vendor` and `lib//vendor`.
  Capitalisation is part of the name, so `Lib` and `lib` are two directories.
- No two `services:` entries may name the **same** service (two bare names, or a bare name and a
  `use:` selector for it).
- A `ports:` `port`, and every `expose:` number, must be **1–65535**; and no two ports may resolve to
  the same Service port (same number + overlapping transport, counting `tcp/udp` as both).
- A `secrets:` **key** must be a valid environment-variable name (a letter or `_`, then letters,
  digits and `_`).

**When the environment is composed** — these depend on the deployment's catalog, on which repository
the environment is *for*, and on how names collide inside the pod, so a file that parses can still be
rejected here:

- A tool `name` that collides with a **reserved container name** — the profile's dev container, or
  KubeCoder's own `home-seed` init container.
- A `homeOverlays` entry whose **derived volume name** (the directory minus its leading dot:
  `.gradle` → `gradle`) is not a valid DNS label, or collides with a built-in one. Naming a built-in
  **verbatim** is a harmless duplicate (`.cache` is fine), but naming it *differently dotted* is
  an error (`cache` is not, and neither is `local` — `.local` is the image-backed directory, not a
  persistent one). By the same rule, two entries that reduce to the same name — yours `gradle` and a
  selected toolchain's `.gradle` — cannot coexist.
- A `shared: true` repo whose URL does not parse, or whose derived clone folder collides with another
  shared repo's. (Two repos landing in the same directory are caught **earlier**, when the file is
  parsed — see the list above.)
- A [`repos:`](#repos) entry landing on the **primary repository's own folder** — shared or ordinary,
  `path` written or derived. The environment's own repository is checked out there, this file
  included, so nothing else may claim it.

A **[mistyped catalog name](#a-mistyped-catalog-name) is deliberately not on either list.** It is
resolved when the environment is composed, like the rules just above — but it does not reject
anything. The environment starts without whatever the name was for, and tells you on its card. That
is its own section, below.

Either way, where a genuine rejection lands depends on what you were doing:

- **Creating, starting or resetting** an environment with a bad `config.yaml` → the environment
  **comes up anyway**, on the default configuration rather than on yours, and an **error** on its
  card says so and quotes what was wrong with the file. Your file is left exactly as you wrote it —
  nothing overwrites it, because it is the file you are about to fix.
- **Syncing** a running environment with a bad `config.yaml` → the sync **fails**, reporting what
  was wrong with the file, and **nothing is applied**. The running environment is untouched.

**What the default configuration costs you.** It is the same one a repository with [no
`config.yaml` at all](#you-do-not-have-to-write-one) gets: launch in the repository's own directory,
the deployment's default profile, the deployment's default GitHub level, and nothing else.
**Nothing you wrote applies** — no extra repositories, no services, no tool sidecars, no ports, no
image builder, none of your `env`, `secrets`, `packages`, `setup` or `homeOverlays` — and the card
reflects that, listing no services and no ports. It can also grant **more** than you asked for: the
deployment's default GitHub level comes with it, so an environment whose `config.yaml` said
`capabilities.github: none` comes up with whatever the deployment defaults to — and reports that
level, so [`kc env describe`](cli/kc-env-describe.md) shows the grant the environment came up on
rather than the one your file asked for. Nothing under such an environment's own `/work` is offered
for clean-up either: with none of your `repos:` in effect, what is checked out there is what the
environment is working in, not a leftover copy.

Fix the file, then **restart** the environment — a [`full-sync`](../behavior/sync.md#the-three-modes),
or a Stop and a Start. The whole file was set aside when the pod was built, so a sync that does not
rebuild the pod puts none of it back, whatever it reports.

### A mistyped catalog name

The four [catalog names](#names-that-come-from-the-catalog) — `profile:`, an entry in `services:`, a
`use:` in `tools:`, and a **value** in `secrets:` — are not checked when the file is parsed, because
the catalogs are not in your repository. They are checked when the environment is **composed**, and
all four behave the same way: a name that is not in its catalog does **not** stop the environment.
It is resolved away, the environment comes up, and a **warning** on its card says what that cost.

| The name that was wrong | What the environment gets instead |
| --- | --- |
| `profile` | the deployment's **default profile** — a different image, and different CPU/memory limits |
| an entry in `services:` | the service is **dropped**: no sidecar, no data directory, none of its ports |
| a `use:` in `tools:` | the toolchain is **dropped**: no sidecar, no ports, none of its home overlays or instructions |
| a **value** in `secrets:` | that one environment variable is **not set**. Every other one still is |

There is no exception among the four: a mistyped secret name is degraded on the same terms as a
mistyped profile.

**The environment is up, but it is degraded, not fine.** A program that needed the missing variable
still fails when you run it — then, not at startup. A substituted profile is a different image with
different limits, not a cosmetic fallback. Read the warnings on the card before concluding the
environment is healthy.

Two things about those warnings:

- **They describe the last startup, not the file as it stands now.** Correcting the name in
  `config.yaml` does not clear the warning, and neither does the catalog gaining the key: the
  variable is injected — and the profile chosen, the sidecars composed — when the pod is **built**.
  **Restart the environment** to apply the correction, and the warning goes with the rebuild.
- **The sync's own answer never mentions them.** A [`kc env sync`](cli/kc-env-sync.md) reports what
  it cloned and what needs a restart; there is no field in that answer for a dropped name, whichever
  sync mode you use. And the card is no substitute for a name you mistyped *since* the last startup —
  it describes that startup, which never saw the name. A name added that way forces no restart of its
  own either, so the sync can report a clean, successful sync and say nothing at all. **Restart the
  environment**, and the warning appears. (A `full-sync` restarts the pod, so it files the warnings
  against that new startup — but it still does not tell you so in its reply.) See [errors and
  warnings](../behavior/lifecycle.md#errors-and-warnings).

Fix the name — the live list is your deployment's, not this manual's — then restart the environment.

**Everything else on this page still refuses the file.** An unknown key, a bad `homeOverlays` entry,
a tool name colliding with a service, a `shared:` repo whose URL will not parse: those still fail a
sync, and at startup they cost you the **whole** file — the environment comes up on the default
configuration, [as above](#validation-and-where-the-errors-show-up), with an error on its card.
Coming up with everything else you wrote intact is what is specific to the four catalog names.

### A service dropped by the deployment

One drop is **not** your typo. A catalog service may need credentials of its own — the operator
writes them on the catalog entry, as [`secrets`](controller-yaml.md#services), naming keys of the
deployment's secret catalog. If the catalog does not hold one of those keys, that service is dropped
just as a mistyped name is: no sidecar, no data directory, none of its ports, the environment
running, a warning on the card.

Your `services:` entry is correct in that case, and re-typing it changes nothing. The warning is
what tells you: it names the **missing catalog key** and points at the secret catalog, where a
mistyped name's warning points back at `.kubecoder/config.yaml`. Nothing you can write in this file
fixes it — the key has to be added to the deployment's secret catalog, which is the operator's to
do. Once it is there, **restart the environment** to pick the service up; as with every warning
here, the card describes the last startup, not how things stand now.

**The card's service list follows the pod, not this file.** A service dropped for a missing catalog
key disappears from the list exactly as a mistyped name does: a running environment lists — and
links the ports of — only the services its pod is actually running. So the list and the warning
cannot contradict each other, and a port link on the card is one that reaches something.

Only the service that declares the missing key is affected. Every other service in your list still
comes up.

## Using both files together

`config.yaml` is read once when the pod is built, by the controller.
[`project.yaml`](project-yaml.md) is read every time its automation runs — by `kc project` inside the
pod, and by the remote project surface an agent drives from outside. The clean arrangement is:

```yaml
# .kubecoder/config.yaml
setup:
  - kc project setup
```

```yaml
# .kubecoder/project.yaml
projects:
  root:
    setup: uv sync --all-packages
```

so the environment's setup and the project's setup are the same thing, defined once, and an agent
that runs `kc project setup` after pulling a change does exactly what pod start does.

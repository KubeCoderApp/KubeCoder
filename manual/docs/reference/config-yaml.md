# `.kubecoder/config.yaml`

`.kubecoder/config.yaml` describes **the environment**: which branch is checked out, which extra
repositories come along, which catalog services and tool sidecars run alongside your code, which
ports are exposed, what the agent is allowed to reach, and what it is told about the place it is
running in.

It lives in the repository the environment was created from, at
`<repo>/.kubecoder/config.yaml`. KubeCoder's **controller** reads it — from the checkout on disk,
every time it builds or rebuilds the pod.

Five of its keys take a **name** from your deployment's catalog rather than defining anything:
`profile`, `services`, a `tools:` entry's `use:`, a `secrets:` value and a `secretFiles:` entry.
[`kc catalog`](cli/kc-catalog.md), run inside any environment, lists the names your deployment has
— see [names that come from the catalog](#names-that-come-from-the-catalog).

## Which file do you want?

Two files, two concerns. Getting this wrong is the most common first mistake:

| | `.kubecoder/config.yaml` | [`.kubecoder/project.yaml`](project-yaml.md) |
| --- | --- | --- |
| Owns | the environment's **shape** | the project's **automation** |
| Read by | the **controller**, when it builds the pod | **`kc`** in the pod, the [remote project surface](project-yaml.md#who-reads-it), and the pod itself at start |
| Holds | repos, profile, services, tools, secrets, ports | `setup` / `build` / `test` / `lint` per component |
| A change takes effect | when the pod is rebuilt (mostly) | on the next run |

Build and test commands do **not** belong in `config.yaml`, and you do not have to wire the two files
together: pod start runs each checkout's `project.yaml` setup on its own — see
[Using both files together](#using-both-files-together).

## You do not have to write one

If the repository has no `.kubecoder/config.yaml`, the controller **writes a default one into the
checkout** the first time it brings the environment up: launch in the repository's own directory,
the deployment's default profile, the deployment's default GitHub level, nothing else. A missing
file is never an error — the environment just comes up plain.

That file is in your checkout, so commit it and edit from there.

This default is for a repository that has **no** file. A file you did write and KubeCoder
**refuses** does not fall back to it: that environment comes up in [recovery
mode](../behavior/recovery-mode.md), on a minimal stand-in pod, with your file left exactly as you
wrote it — see [validation](#validation-and-where-the-errors-show-up).

## When an edit takes effect

This is the half of the file that is not visible in the keys. An edit to `config.yaml` does **not**
reach a running environment by itself, and there is exactly one thing that applies it. One key is
the exception: [`capabilities.capacityExempt`](#capabilitiescapacityexempt) shapes nothing in the
pod, and KubeCoder reads it from the checkout each time it decides whether the environment may
start.

### A restart applies it — all of it

[`kc env restart`](cli/kc-env-restart.md), the **Restart** button in Telegram, or a
[Stop](../behavior/lifecycle.md#stop) followed by a [Start](../behavior/lifecycle.md#start): each of
them builds the environment's pod again from the file as it stands, so each of them applies
everything on this page at once. The keys that *are* the pod — `profile`, `services`, `ports`,
`secrets`, `secretFiles`, `capabilities`, `tools`, `env`, `homeOverlays`, `imageBuilder`, a `repos:`
entry marked `shared: true` — and the keys that are read while the pod is being built — `setup`,
`packages`, `preamble`, `cwd` — take effect together. A **new entry under `repos:`** is cloned by
the same build; an existing checkout is never pulled, moved or deleted.

A restart re-reads the file and composes the environment **before** it stops anything, so an edit
that leaves the file invalid costs you a refusal quoting what was wrong, not your environment.
[`kc env check`](cli/kc-env-check.md) runs that check on its own and restarts nothing, so you can
find out whether an edit composes before you restart on it. What
that rebuild costs, and where you run it from: [restarting an
environment](../behavior/restart.md).

### Only a fresh clone follows `ref`

`ref` (and a `repos:` entry's own `ref`) is the one thing a restart does not apply. An existing
checkout is **never** moved onto another branch. Only a *fresh* clone follows `ref`: a brand-new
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
# `kc catalog`, run inside any environment, lists the profile, service, toolchain and secret names.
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
  fleetAdmin: true          # let this environment's agent drive the whole KubeCoder fleet. Default false
  capacityExempt: true      # hold no slot under the node's environment cap. Default false
  <grant-name>: true        # a kubeconfig grant your deployment declares; absent = its default

# Catalog services that run alongside your code, as sidecars in the same pod.
# `kc catalog` lists the deployment's services.
services:
  - <service-name>          # bare name: run it, expose nothing
  - use: <other-service>    # selector form: run it AND publish these ports on the env's address
    expose: [9000]
    resources:              # optional: override the catalog's limits; must carry limits.memory
      limits:
        memory: 2Gi

# Tool sidecars you can reach with `kc cexec <name> <command>`.
tools:
  - use: <toolchain-name>   # a toolchain from the deployment's TOOLCHAIN catalog (`kc catalog`)
    expose: [9323]          # optional, like a service
    resources:              # optional: override the catalog's limits; must carry limits.memory
      limits:
        memory: 8Gi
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
    value: acme-dev

# Environment variables projected from the deployment's secret catalog: ENV_VAR: <catalog key>.
# `kc catalog` lists the catalog's key names, marking any every environment already gets.
secrets:
  MY_API_KEY: <secret-catalog-key>

# Secrets from the same catalog, written as read-only files at /run/secrets/<key> in the dev
# container and every tool sidecar instead. A key is a file or a variable, never both.
secretFiles:
  - <another-secret-catalog-key>

# apt packages installed into the dev container at pod start, before `setup:`.
packages:
  - libpq-dev

# Shell commands run once at pod start, in `cwd`, after the repositories are checked out,
# `packages:` are installed and each checkout's `project.yaml` setup has run.
setup:
  - ./scripts/seed-dev-data.sh

# Free text about the place the agent is running in — surfaced by `kc env describe`,
# not written into the environment's CLAUDE.md.
preamble:
  instructions: |
    This environment runs the acme web app. Its database is on localhost:5432.
    Use `kc project build` and `kc project test` rather than invoking the build tools directly.

# Ports your code listens on, published on the environment's own address.
ports:
  - name: web
    port: 3000
    type: http
    sslOffload: true        # its link is https; your code goes on speaking plain HTTP
  - name: api
    port: 8080
    type: http              # http://<env-id>.envs.example.com:8080

# Extra directories in the environment's home that survive a pod restart, on top of the
# built-in ones and your profile's. One direct child of the home directory per entry.
homeOverlays:
  - .gradle
  - .m2
```

## Key reference

### `profile`

The **environment profile** — the dev container's image and its CPU/memory limits, and the home
directories the deployment has the profile [keep per environment](#homeoverlays). A name from the
deployment's [catalog](#names-that-come-from-the-catalog); [`kc catalog`](cli/kc-catalog.md) lists
the profiles your deployment has.

- Default: the deployment's default profile.
- **A name the catalog does not have refuses the file** — there is no fallback to the default
  profile. See [a name the catalog does not have](#a-name-the-catalog-does-not-have).
- **Takes effect on the next restart.**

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
- **Its *value* is read when the pod is built**, so a changed `cwd` reaches the environment on its
  next restart. (A *malformed* `cwd` fails the parse of any operation, a restart included — which is
  refused, applying nothing.)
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

**What it is cloned with.** Your deployment configures **one GitHub host** — the host it builds clone
URLs on and holds a token for. An extra repo on that host is cloned with the deployment's own
read-only GitHub token (the same token the primary repo uses). An extra repo on **any other host**
is cloned **anonymously** — so a private repository there cannot be cloned and its clone will fail.
A look-alike host does not count: the whole host has to match, so a URL on `<that-host>.example.net`
is a different host and gets no token.

**A `shared: true` entry must be *on* that host.** The token rule above is about credentials; this
one is stricter and decides whether the entry is accepted at all. A shared entry's URL has to be
`https://<the deployment's GitHub host>/<owner>/<Name>`, with an optional `.git` suffix and an
optional trailing `/`. Anything else — another host, an `ssh://` or `git@…` form, or a URL that does
not resolve to exactly one owner and one repository name — **refuses your file**, and the message
names the host it expected. An ordinary entry carries no such restriction: it may point at any URL
`git clone` can reach, and only its token changes with the host.

- An **ordinary** entry (`shared` absent or `false`): adding one is picked up by the next restart —
  the missing checkout is cloned, and pod start runs its
  [`setup`](project-yaml.md#setup-build-test-lint). That is all the restart does for it, so you can
  skip the restart: `git clone` the entry's URL into the folder it names yourself and run
  `kc project setup` in it, and the next restart finds the checkout and leaves it alone. Removing
  one changes nothing; the checkout stays on disk.
- A **shared** entry: the clone is made outside `/work` and mounted in, so adding one, removing one
  or flipping `shared` changes the pod's *mounts*. The restart clones it into the pool and brings the
  pod back with the mount in place. See [what a restart does to your working
  tree](../behavior/restart.md#what-it-does-to-your-working-tree-almost-nothing).
- A restart **never pulls** an existing checkout and **never deletes** one.

**What a shared repo is.** One clone, bind-mounted into every environment of the same primary
repository — never across projects: two projects that both mark one repository `shared: true` each
get a clone of their own. It exists for a trade-off: give every environment its own clone of a
repository they all write to and there is a lot of rebasing; share it and several agents write into
the same clone. Its intended use is a spec repo — a repository tracking the working documents that
support coding work — though not its only one.

**Seeing what an environment declares.** Inside the environment,
[`kc env describe`](cli/kc-env-describe.md) ends with a `repos:` block — `repos` in its
`--output=json` — listing the primary repository first and then each entry here in order: its URL,
the absolute folder it is checked out or mounted at (`/work/<path>`), whether it is shared, and the
`ref` it names, if any. It reads this file as it stands, so an entry you just added is listed before
the restart that clones it. When the file is invalid, or the environment is in
[recovery mode](../behavior/recovery-mode.md), only the primary repository is listed.

A repository you need for one task rather than for the environment is not an entry at all: clone it
yourself under `/work/scratch/<Repo>`, where it stays out of the session picker and is never set up
at pod start ([where it goes](../behavior/persistence.md#work-your-checkouts)).

### `capabilities`

#### `capabilities.github`

`none` | `rw`. `rw` projects a GitHub token into the environment, so `gh` and `git push` work.

- Default: `none` (but the *auto-written* default manifest uses the deployment's configured level).
- **Takes effect on the next restart.**
- The token is the **deployment's**, one for every `rw` environment, and its scopes are set where it
  was minted, not here. One scope is easy to miss: GitHub refuses a push that adds or changes a file
  under `.github/workflows/` unless the token carries **`workflow`**, so a repository that runs
  GitHub Actions needs the deployment's token minted with that scope — or its workflow edits are
  the one thing an environment cannot push. The refusal is GitHub's, and it reads as a plain
  permission error on the push.

#### `capabilities.fleetAdmin`

`true` | `false`, default `false`. It lets the agent in this environment drive **the whole KubeCoder
fleet** rather than only the environment it is running in: KubeCoder's own MCP tools are registered
in every Claude session the environment launches — a headless session created without them
([`--disable-fleet-admin`](../using/automation.md#headless-sessions-from-a-script)) aside — and
through them the agent can list, create,
start, stop and delete *other* environments, run their projects' build/test/lint commands, hold
sessions inside them, read and write the files in their `/work`, and manage every project's
[timers](../behavior/timers.md).

Turn it on for an environment whose job is operating KubeCoder itself, and leave it off everywhere
else. It is not a sandbox: another environment is someone else's workspace, and the agent is told so
in its guidance file, but nothing stops it acting there.

Two things have to be true, exactly as for [`imageBuilder`](#imagebuilder): this key, **and** your
deployment being set up to hand environments its MCP adapter. If it is not, the key still parses and
the environment starts without fleet reach, carrying a **warning** that says this deployment cannot
provide it. Your file is right in that case and nothing you change in it turns fleet reach on: take
that one to whoever runs KubeCoder.

- **Takes effect on the next restart** — it changes what the pod carries.
- What the environment holds is the deployment's own MCP credential, shared with every other
  `fleetAdmin` environment. There is no per-environment identity behind it, so nothing distinguishes
  one granted environment's actions from another's.

#### `capabilities.capacityExempt`

`true` | `false`, default `false`. It takes this project's environments out of the node's
[environment cap](controller-yaml.md#nodes): an exempt environment
holds no slot, and starting, restarting or resetting it is never refused because the node is full —
nor is a restart [KubeCoder gives it
itself](../behavior/restart.md#when-kubecoder-restarts-it-for-you). It is for an environment that
uses almost no memory and must always be startable.

- **Creating an environment is not exempt.** The key is read from the environment's checkout, and a
  new environment has none until it has been created, so a create counts against the cap like any
  other and is refused at a full node.
- **It covers the count, nothing else.** A node with no limit configured at all refuses an exempt
  environment as it refuses every other.
- **Exempt environments have no limit of their own.** They are left out of the count entirely, so
  whoever sets the cap sizes it for the rest. The capacity views and the at-capacity
  refusal name them beside the count: `Running environments: 5 / 5 (+2 exempt)`. Their memory is
  still memory the node carries, and the committed-memory figure includes it.
- **A scheduled [timer](../behavior/timers.md#starting-a-stopped-one) run needs no slot to start
  one**: it does not queue behind runs waiting for a slot, and never takes an overflow slot for it.
- **It applies without a restart.** KubeCoder reads the key from the environment's checkout on disk
  each time it decides, so an edit there counts from that moment. A commit pushed elsewhere does
  not: KubeCoder never pulls a checkout that exists, so the file in the environment's own checkout
  has to carry the key.
- **The file has to be there.** An environment whose `config.yaml` is missing or invalid, or one in
  [recovery mode](../behavior/recovery-mode.md), is not exempt.
- [`kc env describe`](cli/kc-env-describe.md) shows it as `capacity-exempt:` under
  `capabilities:`.

#### The kubeconfig grants

Beside `github`, `fleetAdmin` and `capacityExempt`, `capabilities` takes one key per **kubeconfig
grant your deployment declares** —
`<grant-name>: true` or `<grant-name>: false`. The names are not KubeCoder's and this manual cannot
list them: each is declared by a [`kubeconfigs`](controller-yaml.md#kubeconfigs) entry in the
deployment's controller config, next to the file that grant unlocks. Read that config, or ask
whoever runs the deployment. A name it does not declare **refuses your file**, and the message lists
the names it does declare.

A grant is a **three-state** switch:

- **absent** — inherit the deployment's default for that grant (this is the normal case);
- `true` — force it on;
- `false` — force it off, even where the deployment defaults it on.

The value must be a boolean. A quoted `"true"`, a number, or anything else that is not `true` or
`false` fails the file when it is parsed.

So on a deployment declaring the grants `kubeDevWrite` and `kubePrdWrite`, a file that takes the
first and refuses the second reads:

```yaml
capabilities:
  kubeDevWrite: true
  kubePrdWrite: false
```

**What a grant gets you is a file under `~/.kube`.** The deployment declares one kubeconfig file per
`kubeconfigs` entry, and your pod is built with exactly those whose grant is in effect for it. An
entry that declares **no** grant reaches every environment and is not something a repository can turn
off. The file named `config` is the one `kubectl` reads when no `--kubeconfig` flag is passed; any
other file is **not** merged into `KUBECONFIG` and is reached only by naming it with `--kubeconfig`.
What each file reaches is the deployment's own wording, and the environment's guidance file carries
it verbatim.

**The `kubectl` binary is a separate matter from the grant.** Your deployment may ship it in the
profile's dev image, or keep the cluster tooling in a toolchain you select with
[`tools:`](#tools). Either way the kubeconfigs are the same files: a tool sidecar shares the
environment's home, so `~/.kube` holds there exactly what it holds in the dev container, and
`kc cexec <toolchain> kubectl --kubeconfig ~/.kube/<file> …` reads the same grant.

**An ungranted file is absent, not empty.** `~/.kube` is rebuilt with the pod and holds exactly the
files that were projected into it, so `ls ~/.kube` answers the question outright and there is no
zero-byte file to mistake for a broken one.

**Takes effect on the next restart** — the grant reaches the environment as a file mounted into the
pod, so a running pod cannot take it on. A file whose **contents** your deployment has renewed needs a
new pod as well, and KubeCoder makes that restart itself the next time it starts ([when KubeCoder
restarts it for you](../behavior/restart.md#when-kubecoder-restarts-it-for-you)).

### `services`

Catalog services — a database, object storage, a message broker, whatever your deployment curates —
that run **as sidecars in your pod**, reachable on `localhost`. Two forms, mixable in one list:

```yaml
services:
  - <service-name>        # bare name
  - use: <other-service>  # selector form
    expose: [9000]        # optional: publish these of its ports on the environment's own address
    resources:            # optional: override the catalog's resources for this environment
      limits:
        memory: 2Gi
```

`expose` is what makes a service port reachable from **outside** the pod, on the environment's
address. Inside the pod, a service is on `localhost` whether it is exposed or not.

`resources` is optional, and only the selector form carries it. Absent, the service runs under the
catalog's resources — `kc catalog` shows its memory limit. Set, it must carry `limits.memory`, and
it is laid over the catalog's block key by key within `limits` and `requests`: what you write wins,
and what you leave out (a catalog CPU limit, say) keeps the catalog value. It can lower a limit as
well as raise one. Use it when this repository asks more of a service than its default allows —
without changing the default for every other environment.

The names come from the deployment's [catalog](#names-that-come-from-the-catalog), and [`kc
catalog`](cli/kc-catalog.md) lists them. Where the catalog gives a service a data folder, that data
lives in the environment's own storage and survives a restart (a service the catalog declares no
data folder for is ephemeral — its writes go with the pod). A name the catalog does not have
**refuses the file** ([a name the catalog does not have](#a-name-the-catalog-does-not-have)). A
service sees your `/work` — shared repositories included — only where its catalog entry sets
[`mountWork`](controller-yaml.md#services), and it can then read and write your checkouts; `kc
catalog` shows `mounts /work read-write` under such a service. No other service sees `/work` at all.
A service you named **correctly** can refuse it too, for a reason that is not in this file at all —
see [a key the catalog is missing](#a-key-the-catalog-is-missing).

Listing the **same service twice** — two bare names, or a bare name and a `use:` selector for the same
service — is rejected when the file is parsed. Each `expose` port number must be between **1 and
65535**, and none of [KubeCoder's own](#ports), 44500 to 44599. **Takes effect on the next restart** —
adding or removing a service, and changing its `expose` or `resources`.

### `tools`

Tool sidecars: extra containers in the same pod, sharing `/work` — shared repositories included —
and the home directory, and ready for [`kc cexec <name> <command>`](cli/kc-cexec.md) — including
[from inside another tool](../behavior/cexec.md#where-you-can-run-it). This is how a
repository gets a heavyweight toolchain (a browser stack, a compiler, a document renderer) without
bloating the dev image.

**A tool container starts as its image, and [`packages:`](#packages) does not reach it.** A system
package the image lacks is installed by the repository's
[`project.yaml` setup](project-yaml.md#a-system-package-a-tool-container-lacks), with
`kc cexec <tool> sudo apt-get`.

You do not give a tool a command to run. KubeCoder replaces the image's own command with the small
agent that serves `kc cexec` for that container — which is both what keeps the container running and
what makes it reachable. That is also why the containers `kc cexec` can reach are exactly your
`tools:` entries: a `services:` sidecar runs its own program and is not a `kc cexec` target.

Name anything else — a `services:` sidecar, or a typo — and `kc cexec` says that tool is not
available in this environment and lists the ones that are, so the name you meant is usually right
there. The same refusal reminds you to [restart](../behavior/restart.md) if you have just added the
tool to this file: a tool sidecar exists only once the environment has been rebuilt with it.

An entry is **either** a catalog selector **or** an inline tool.

**The selector form** — a curated toolchain from the deployment's
[catalog](#names-that-come-from-the-catalog), whose names [`kc catalog`](cli/kc-catalog.md) lists:

```yaml
tools:
  - use: <toolchain-name>
    expose: [9323]     # optional: publish these of its ports on the environment's address
    resources:         # optional: override the catalog's resources for this environment
      limits:
        memory: 8Gi
```

The container is named after `use`, so that is what you pass to `kc cexec`. Toolchains are their own
catalog — a name that exists there is **not** thereby a `profile` or a `services:` name. A `use:` the
catalog does not have **refuses the file** ([a name the catalog does not
have](#a-name-the-catalog-does-not-have)).

`resources` is optional. Absent, the toolchain runs under the catalog's resources — `kc catalog`
shows its memory limit. Set, it must carry `limits.memory`, and it is laid over the catalog's block
key by key within `limits` and `requests`: what you write wins, and what you leave out (a catalog CPU
limit, say) keeps the catalog value. It can lower a limit as well as raise one. Use it when this
repository's work outgrows the default — a browser test suite, a large build — without changing the
default for every other environment.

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

On the next restart, whichever key you edited: a tool added or removed, its `image`, `workingDir`,
`env` or `resources`, and equally its `shmSize`, `activationWrapper`, `instructions` or a selector's
`expose`. They are delivered by different parts of the pod — the container spec, a pod volume, a port
on the environment's Service, files handed to the environment — and the rebuild carries all of them.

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

`KUBECODER_TOOL_NAME` is the one to reach for. A shell you open with `kc cexec <tool>`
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
environment of *the container it was run in* — normally the dev container's — layered on top and
minus the `KUBECODER_*` names; the full rule is
on [how `kc cexec` behaves](../behavior/cexec.md#the-environment-it-runs-in), and the trap in it is
[the caveat below](#the-cexec-name-caveat-some-names-never-reach-a-tool).

### `imageBuilder`

`true` gives the environment a **container-image builder** — an extra sidecar in the pod, and a
`kaniko` command in the dev container that builds an image against it. Default `false`.

```yaml
imageBuilder: true
```

```sh
kaniko --destination registry.example.com:5000/my-app:dev   # build and push
kaniko --no-push                      # build only, to prove the Dockerfile
kaniko -h                             # the flags it owns, and the ones it refuses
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

**Each build starts on a clean builder.** The image layers and files a build unpacks inside the
builder are cleared before the next build starts — including those of a build that failed part-way
through, which is the case that would otherwise leave half an image in the way. So a failed build is
not a reason to restart the environment: run the next one.

**Nothing a build starts outlives it.** A server that a `RUN` step starts, to try the image out for
example, is ended when the build ends, one that put itself in the background included, so its port is
free again. The build's output says so:
`kanikod: ended 17 processes this build left running: nginx`. This holds for a build that failed or
that you interrupted too.

Two things have to be true for the builder to exist: this key, **and** your deployment carrying an
image builder at all ([`kaniko`](controller-yaml.md#kaniko)). If the deployment has none, the key
still parses and the environment starts without a builder, carrying a **warning** that says this
deployment has no image builder — on its card, in `kc status` and in `kc env describe`. Your file is
right in that case, and nothing you change in it turns a builder on: take that one to whoever runs
KubeCoder. Turning the key on or off changes the pod's containers, so it takes effect on the
environment's next [restart](../behavior/restart.md).

The builder is **not** a toolchain: it is not in the toolchain catalog, `kc catalog` does not list
it, and `kc cexec` cannot reach it. `kaniko` is a command in the dev container, like `kc`. An
environment that *has* a builder names it under `tools & services` in
[`kc env describe`](cli/kc-env-describe.md), so an agent inside can tell it is there.

### `env`

Plain, non-secret environment variables for the dev container — the setup-specific configuration a
project needs that is *not* secret: which Keycloak realm to authenticate against, which endpoint to
call, a feature flag. Every command you run in the environment sees them, and so does every tool
sidecar you reach with [`kc cexec`](cli/kc-cexec.md) — with one caveat about *names*, below.

```yaml
env:
  - name: KEYCLOAK_REALM      # the variable name your code reads
    value: acme-dev           # the value, written here in plain text
```

**Your deployment may already declare some.** An environment profile can carry a setup-wide `env`
block in the same `{name, value}` shape, authored by whoever deployed KubeCoder (see
[`profiles`](controller-yaml.md#profiles)). The two levels are **merged**: a name declared at only
one of them is present as declared, and on a name declared at both, **the value you write here
wins**. So the profile holds what is true for the whole deployment, and this file overrides it for
the one project that differs. The deployment can also set plain variables on every environment
whatever its profile (the controller config's top-level [`env`](controller-yaml.md#env)); for one of
those, your own declaration of the name — in `env:` or in [`secrets:`](#secrets) — is the one this
environment gets.

**Not for secrets.** The value lives in your repository in the clear. There is no `valueFrom` — it
is not a key this block has, so a file that reaches for it is rejected as an unknown key rather than
quietly ignored. Secret material has its own path: [`secrets`](#secrets) projects values from the
deployment's catalog without them ever appearing in your repo, and [`secretFiles`](#secretfiles)
writes them to files.

**Do not name the same variable in both blocks.** The duplicate rule below covers one `env:` block;
nothing checks a name across `env:` and `secrets:`. Declaring it in both is accepted, and *both*
entries are written into the pod's spec — the `secrets:` one last. Which of the two the process then
sees is Kubernetes' to resolve, not something KubeCoder decides, so the file no longer tells you
what the variable holds. Pick one block per name.

**Takes effect on the next restart.** Environment variables are baked into the pod's spec, so a
running pod cannot absorb a change in place: adding a variable, removing one, or editing a value all
wait for the pod to be recreated.

#### Names you cannot use

A name is rejected **when the file is read** — the environment does not start, or the restart is
refused and applies nothing. Three rules:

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
your repository. [`kc catalog`](cli/kc-catalog.md) lists the catalog's key names — never a value.
A tool that reads its secret from a file rather than a variable takes the key under
[`secretFiles`](#secretfiles) instead.

**Name it something your app does not read itself**, such as `MY_API_KEY_SECRET`, and hand it over
only where it is meant (`kc cexec <tool> sh -c 'MY_API_KEY=$MY_API_KEY_SECRET <command>'`): a
projected secret reaches every command the environment runs, including
[`kc cexec`](../behavior/cexec.md) and [`kc project test`](cli/kc-project-test.md), so under the
app's own name a test that expects the fallback fails and prints the real value into its report, the
log and the transcript.

**Your deployment may already give every environment some.** Its operator can name secrets that
reach every environment's dev container with no entry in this file (the controller config's
[`secrets`](controller-yaml.md#secrets)). `kc catalog` marks each one with every variable it arrives
as — `<secret-catalog-key> (in every environment as <ENV_VAR>)` — and that variable needs no line
here. Declaring it here anyway, in `secrets:` or in [`env:`](#env), is allowed: your entry is the one
this environment gets.

A value the catalog does not hold **refuses the file** — the environment does not come up a variable
short ([a name the catalog does not have](#a-name-the-catalog-does-not-have)). A key you have only
just added to the catalog is worth reading about there: it can be refused for a while after it
starts existing.

The **key** on the left must be a valid environment-variable name — a letter or `_`, then letters,
digits and `_`. A key like `1KEY` or `MY-KEY` is rejected when the file is parsed. (There is no
restriction on which names you may use here, unlike [`env`](#env) — a `secrets` key is yours to
choose.)

**Adding, changing or removing an entry takes effect on the next restart.** A **value** that changes
in the catalog needs a new pod too, because the variable is set when the pod starts, and KubeCoder
sees to that one itself: the next time KubeCoder starts, it [restarts the running environments that
hold the old value](../behavior/restart.md#when-kubecoder-restarts-it-for-you). Restart the
environment yourself if you need the new value sooner.

### `secretFiles`

Secrets from the deployment's **secret catalog**, written into the environment as **files** rather
than environment variables — for a tool that reads a password or a key from a path:

```yaml
secretFiles:
  - <secret-catalog-key>                       # becomes /run/secrets/<secret-catalog-key>

env:
  - name: MY_TOOL_PASSWORD_FILE                # however your tool is told where the file is
    value: /run/secrets/<secret-catalog-key>
```

Each entry is a key in the deployment's [catalog](#names-that-come-from-the-catalog), and each
becomes the file `/run/secrets/<key>`, holding the value exactly as the catalog stores it.
[`kc catalog`](cli/kc-catalog.md) lists the catalog's key names. Nothing else names the files —
[`kc env describe`](cli/kc-env-describe.md) does not list them — so point your tool at the path
yourself, as the `env:` entry above does.

- **Where they are.** In the dev container and in every tool sidecar you reach with
  [`kc cexec`](cli/kc-cexec.md), at the same path in each, so a tool run through `cexec` finds the
  file the dev container's variable points it at. No service sidecar has them.
- **Read-only, and readable by you.** Each file belongs to root, its group is the environment user's
  and its mode is `0440`: the environment's user can read it, and nothing in the environment can
  write, replace or delete it. The files are held in memory and never written to the environment's
  disk, so no copy outlives the pod.
- **A file, not also a variable.** This file does not also set a listed key as an environment
  variable, and naming the same key as a [`secrets:`](#secrets) value as well refuses the file when
  it is parsed — pick one. What your deployment hands every environment is not affected: one of its
  [every-environment secrets](controller-yaml.md#secrets) for that key, or the GitHub token
  [`capabilities.github`](#capabilities) grants, still arrives as its variable beside the file.
- **A key the catalog does not hold refuses the file**, as a `secrets:` value does ([a name the
  catalog does not have](#a-name-the-catalog-does-not-have)). A key listed twice is refused when the
  file is parsed.

**Adding or removing an entry takes effect on the next restart.** A **value** changed in the catalog
does not wait for one: the file in the running environment follows it once your deployment's catalog
has picked the change up.

### `packages`

apt packages installed into the dev container at pod start (`apt-get update`, then
`apt-get install -y <packages>`), **before** `setup:` runs.

They go into the dev container **only**. A [tool container](#tools) never gets them: a system
package a tool lacks is installed by the repository's
[`project.yaml` setup](project-yaml.md#a-system-package-a-tool-container-lacks).

- Default: none — no install runs at all.
- The install is *advisory*: if it fails, the environment still comes up. The failure is reported in
  the environment's setup status, and the environment also carries a
  [warning](../behavior/lifecycle.md#errors-and-warnings) naming the commands that failed.
- **Read when the pod is built** — a change waits for the next restart.

Packages are reinstalled on every pod start, so keep the list short; anything heavy belongs in a
profile image or a tool sidecar.

### `setup`

Shell commands run once at pod start, in `cwd`, as the environment's user, after the repositories
are checked out, `packages:` are installed and each checkout's `project.yaml` setup has run. They run
in order.

- Default: none.
- *Advisory*: a failing command does not fail the environment. The result shows up in the
  environment's setup status, the environment carries a
  [warning](../behavior/lifecycle.md#errors-and-warnings) naming the commands that failed, and
  Claude sessions start regardless.
- **Read when the pod is built** — an edited `setup:` runs on the next restart, not before it.

**A `kc project setup` line is not something you need here.** Pod start runs
[`.kubecoder/project.yaml`](project-yaml.md#setup-build-test-lint)'s `setup` itself — in the primary
repository and in every extra [`repos:`](#repos) checkout that carries a `project.yaml`, each one its
own step in the environment's setup status. Put a command here only for something a project's own
setup does not cover. A `kc project setup` line still works; it just runs that checkout's setup a
second time.

### `preamble`

```yaml
preamble:
  instructions: |
    Free text.
```

Free text about the environment, surfaced by [`kc env describe`](cli/kc-env-describe.md) — the
per-environment rundown an agent runs to learn where it is. Use it for the things a newcomer would
need to be told: which service is on which port, which commands to prefer, what not to touch. Static
text — no templating, no substitution. `kc env describe` wraps any line too long to fit and prints
every line that does fit exactly as you wrote it, so your own line breaks survive and an indented
line keeps its indent. **Wrap at 76 characters**, counting any indent you type into the line, and
nothing is re-wrapped. A long word is never broken, so a URL you put here stays copy-pasteable —
that line runs past the edge instead.

Default: empty. **Read when the pod is built.**

### `ports`

The ports **your own code** listens on (as opposed to a catalog service's ports, which are exposed
via `services[].expose`). Each entry:

| Key | Meaning |
| --- | --- |
| `name` | the port's name. **Required**; a DNS label (lowercase letters, digits and `-`, ≤63 chars), unique among ports. With `sslOffload`, and where your KubeCoder has an HTTPS proxy, the port's own name starts with it |
| `port` | the port number your code listens on. **Required** |
| `type` | `http` (default) \| `https` \| `tcp` \| `udp` \| `tcp/udp` |
| `sslOffload` | `true` = the port has HTTPS, and KubeCoder passes plain HTTP on to your code. Only valid on a `http` port. Default `false` |

How the port is reached:

- plain `http` → `http://<env-id>.envs.example.com:<port>`
- `https` (your app serves its own TLS) → `https://<env-id>.envs.example.com:<port>`
- `http` + `sslOffload: true` → **`https://<name>.<env-id>.envs.example.com`**, or
  **`https://<env-id>.envs.example.com:<port>`** where your KubeCoder has no HTTPS proxy. Your app goes on
  speaking plain HTTP and needs no certificate
- `tcp` / `udp` / `tcp/udp` → reachable on `<env-id>.envs.example.com:<port>`, but not a URL

**Where the `https` link has the port's number in it, install KubeCoder's root certificate** on each
machine that opens it. That is once per machine, for all your environments:
[HTTPS on a port](../behavior/https.md#installing-the-root-certificate) has the steps for each system.
Plain `http` on such a port leads on to `https`, so a device or a script without the root can't use it.
Give that one a second port, without `sslOffload`. An environment has room for 40 such ports.

The port **number** must be between **1 and 65535**, and none from **44500 to 44599**: those are
KubeCoder's own in every environment. Your code can't listen on one of them either, also when the port
isn't declared here, which KubeCoder can't see and so doesn't refuse. And no two ports may resolve to the
**same Service port** — the same number *and* an overlapping transport. `tcp/udp` counts as both TCP and
UDP on its number, so `tcp/udp: 8080` clashes with `tcp: 8080` or with `udp: 8080`; a plain
`tcp: 8080` and `udp: 8080` on the same number is fine. Each of these problems is rejected when the file
is parsed.

#### When a `ports:` edit takes effect

On the next restart, like [`tools`](#tools): a port added, removed, renamed or renumbered, an
existing port's `type`, and `sslOffload` toggled on one.

### `homeOverlays`

Extra directories in the environment's home that are **persisted per environment** — they survive a
pod restart and a Stop → Start, start empty, and belong to this environment alone. Use it for a
package manager's cache or toolchain store that would otherwise be re-downloaded on every pod start:

```yaml
homeOverlays:
  - .gradle
  - .m2
```

**KubeCoder builds in four, and every environment already has them**, so do not declare them:

`.vscode-server`, `.vscode-cli-servers`, `.vscode-remote-containers` and `.vscode-cli-data`.

That list is deliberately short — it holds only KubeCoder's own VS Code state. **Your
[profile](#profile) can add more**: the deployment can give it directories every environment on it
keeps — typically ones the dev container's own tools write into, such as a general cache directory.
**There is no built-in slot for a language's global-install directory or a package manager's
store**: if a toolchain needs one, the toolchain declares it (below); if your repository needs one,
declare it here. Nothing is persisted by accident.

Everything else in the home is either the [one shared home](../behavior/persistence.md#the-one-home-every-environment-shares)
every environment mounts, or one of the two directories rebuilt with the pod — `~/.local`, which is
image content, and `~/.kube`. The whole picture — and what a Reset keeps — is
[what survives, and what does not](../behavior/persistence.md).

A directory you name here also exists in the shared home, so **every other environment has it too** —
as an ordinary shared directory it can write in, not as a view of your environment's copy. Only this
environment gets the per-environment directory mounted over it.

Each entry is a **single direct child** of the home directory: not absolute, no `/`, not `.` or
`..`. Anything else is rejected. Naming one of the four, or one your profile declares,
**verbatim** is harmless — the lists are merged, not duplicated — but naming one with different
dotting (`vscode-server` for the built-in `.vscode-server`, `cache` beside a profile's `.cache`, or
`local` for the image-backed `.local`) is an error, as are two entries that reduce to the same name;
see [Validation](#validation-and-where-the-errors-show-up).

**`.kube` is reserved too, in every spelling.** KubeCoder builds that directory fresh in each pod
for the [kubeconfig files](#the-kubeconfig-grants) it projects, and it
is not a persistent overlay — so unlike the four above, even the verbatim `.kube` is rejected rather
than merged. `kube` is rejected for the same reason.

**A selected toolchain can contribute overlays too.** A catalog toolchain declares the persistent
home directories it needs on its own entry, and the controller merges four lists — the built-in
one, your profile's, yours, and every toolchain your `tools:` selects — deduplicating across all
four. (A selector
naming a toolchain the catalog does not have never gets that far: it
[refuses the file](#a-name-the-catalog-does-not-have).) So a
toolchain that needs a package-manager cache persisted already brings it, and you do not have to
know which directory that is. If you want to know anyway — to decide whether your own entry is
redundant — [`kc catalog`](cli/kc-catalog.md) lists each toolchain's overlays on its entry, from
inside any environment; see [`toolchains`](controller-yaml.md#toolchains). The same duplicate rules
apply across the merged set: naming a toolchain's directory verbatim is harmless, naming it
differently dotted is not.

**Takes effect on the next restart.** Each overlay is a directory mounted over the shared home, and
a running pod cannot pick one up, so adding or removing an entry — yours, or one your profile or a
selected toolchain brings — waits for the pod to be rebuilt.

## Names that come from the catalog

Five things in this file are **names, not definitions**, each drawn from one of four **separate**
catalogs:

| In the file | Resolved against |
| --- | --- |
| `profile` | the deployment's **profiles** |
| an entry in `services:` | the deployment's **services** |
| a `use:` in `tools:` | the deployment's **toolchains** |
| a **value** in `secrets:` | the deployment's **secret catalog** |
| an entry in `secretFiles:` | the deployment's **secret catalog** |

The four namespaces are separate: a name that is a toolchain is not thereby a profile. None of them
is resolved against anything in your repository — they belong to your KubeCoder deployment. That is
what makes them useful: the operator curates each thing once, and every repository selects it by
name.

**This manual cannot list the names**, because they are per-deployment and change without any code
change. From inside an environment, [`kc catalog`](cli/kc-catalog.md) prints your deployment's live
list — the services, toolchains, secret names and profiles you select here (`--output=json` for a
machine-readable form). That is the list to copy names from when authoring this file.

Where those names *come from* depends on which of the four catalogs you are after:

- **Profiles, services and toolchains** come from the **controller config** — the chart's
  controller-config values for your deployment, delivered at deploy time.
- **Secret catalog keys** do not. They are the keys of the deployment's catalog Secret, which the
  operator fills — so a key becomes usable as soon as that Secret holds it, with no controller config
  change and no redeploy.

Either way the operator who deployed KubeCoder owns those, and that is who to ask to *add* a name. The
examples on this page use `<placeholder>` names for exactly that reason: substitute your deployment's.

What the manual *can* tell you is what a catalog entry may say about itself — the schema those
per-deployment names are declared with, and what each key does.
[`controller.yaml` (Helm config)](controller-yaml.md) documents it in full.

A name that is not in its catalog is **not** caught when the file is parsed — it is caught when the
environment is composed, and all five are caught the same way: the file is refused, and one message
names every name that was wrong. See [a name the catalog does not
have](#a-name-the-catalog-does-not-have).

## Validation, and where the errors show up

The file is rejected in two places. Start here:

**When the file is parsed:**

- **An unknown key is an error, not a warning.** A typo (`porst:`, `sslOfload:`) fails the whole
  file. There is no key that is silently ignored.
- A tool `name` and a port `name` must be DNS labels; port names must be unique among ports; tool
  names must be unique among tools and must not collide with a service name.
- An inline tool **must** declare `resources`, carrying `limits.memory`; a `tools:` or `services:`
  `use:` selector that declares `resources` must carry `limits.memory` too.
- An [`env`](#env) entry's `name` must be a well-formed environment-variable name (a letter or `_`,
  then letters, digits and `_`), must not be one the platform owns (anything starting `KUBECODER_`,
  or one of the exact names `HOME`, `PATH`, `TZ`, `GH_TOKEN`, `VSCODE_CLI_DATA_DIR`,
  `VSCODE_CLI_USE_FILE_KEYCHAIN`, `VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT`), and must not repeat
  another `env` name. A platform-owned name is **refused**, not quietly dropped — see [names you
  cannot use](#names-you-cannot-use).
- `shmSize`, when present, must be a positive Kubernetes quantity (`512Mi`, `1Gi`, `1.5Gi`, `2G`).
- A [`capabilities`](#capabilities) key other than `github`, `fleetAdmin` and `capacityExempt` is a
  **kubeconfig grant**, and its value must be a boolean. A quoted `"true"` or a number there fails
  the file. *Which* names are admissible is your deployment's, so that part is checked later — see
  below.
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
- A `ports:` `port`, and every `expose:` number, must be **1–65535** and none of KubeCoder's own,
  **44500–44599**; and no two ports may resolve to the same Service port (same number + overlapping
  transport, counting `tcp/udp` as both).
- A `secrets:` **key** must be a valid environment-variable name (a letter or `_`, then letters,
  digits and `_`).
- A `secretFiles:` entry must not appear twice, and must not also be a **value** in `secrets:` — a
  catalog key reaches the environment as a file or as a variable, not both.

**When the environment is composed** — these depend on the deployment's catalog, on which repository
the environment is *for*, and on how names collide inside the pod, so a file that parses can still be
rejected here:

- A tool `name` that collides with a **reserved container name** — the profile's dev container, or
  KubeCoder's own `policy-render` and `home-seed` init containers.
- A `homeOverlays` entry whose **derived volume name** (the directory minus its leading dot:
  `.gradle` → `gradle`) is not a valid DNS label, or collides with a built-in one. Naming a built-in
  **verbatim** is a harmless duplicate (`.vscode-server` is fine), but naming it *differently
  dotted* is an error (`vscode-server` is not, and neither is `local` — `.local` is the image-backed
  directory, not a persistent one). By the same rule, two entries that reduce to the same name —
  yours `gradle` and a selected toolchain's `.gradle`, or yours `cache` and your profile's `.cache` —
  cannot coexist.
- A `shared: true` repo whose URL is not an HTTPS URL on the deployment's [configured GitHub
  host](#repos) resolving to a single `owner/Name`, or whose derived clone folder collides with
  another shared repo's. (Two repos landing in the same directory are caught **earlier**, when the
  file is parsed — see the list above.)
- A [`repos:`](#repos) entry landing on the **primary repository's own folder** — shared or ordinary,
  `path` written or derived. The environment's own repository is checked out there, this file
  included, so nothing else may claim it.
- A **[name the catalog does not have](#a-name-the-catalog-does-not-have)** — `profile:`, an entry
  in `services:`, a `use:` in `tools:`, a **value** in `secrets:`, or an entry in `secretFiles:`.
  The catalogs are not in your repository, so these cannot be checked any earlier. A service you
  named correctly can be rejected here too, over [a key the catalog is
  missing](#a-key-the-catalog-is-missing) that the service itself needs. Both have their own
  sections, below.
- **More than 40 `sslOffload` ports**, where your KubeCoder has no HTTPS proxy.
- A [**kubeconfig grant**](#the-kubeconfig-grants) your deployment does not declare. The admissible
  grant names live in the deployment's controller config, not in your repository, so this one cannot
  be checked any earlier either. The refusal lists the names the deployment *does* declare, and rides
  in the same one message as every other name that was wrong.
- `capabilities.github: rw` where the deployment's secret catalog holds **no GitHub token**. That
  key is required only of the environments that ask for it, so a deployment can run without one until
  a repository requests `rw` — and it is then that repository's file that is refused, naming the
  missing catalog key. Dropping to `github: none` gets the environment back; adding the key is the
  operator's to do.

Where a rejection lands depends on what you were doing:

- **Creating, starting or resetting** an environment with a bad `config.yaml` → the environment
  **comes up anyway**, in [recovery mode](../behavior/recovery-mode.md) rather than on your file, and
  an **error** on its card says so and quotes what was wrong. Your file is left exactly as you wrote
  it — nothing overwrites it, because it is the file you are about to fix.
- **Restarting** a running environment with a bad `config.yaml` → the restart is **refused**,
  reporting what was refused, and **nothing is applied**. The pod is not even stopped:
  the environment carries on running exactly as it was.

**What recovery mode costs you.** The environment comes up on a minimal stand-in pod: your
repository checked out where it always is, the environment's disk, and [whatever this deployment
gives every environment](../behavior/recovery-mode.md#what-a-recovery-environment-gives-you), on the
deployment's default profile. **Nothing you wrote applies** — no extra repositories, no services, no
tool sidecars, no ports, no image builder, none of your `env`, `secrets`, `secretFiles`, `packages`,
`setup` or `homeOverlays` — and the card reflects that, listing no services and no ports. It never
grants **more** than you asked for either: a recovery environment's GitHub level is `none`, its
fleet reach is off and it is not [capacity-exempt](#capabilitiescapacityexempt), whatever your file
said and whatever the deployment defaults to, so [`kc env describe`](cli/kc-env-describe.md) never
reports a credential the environment is not holding. Nothing under such an environment's own `/work`
is offered for clean-up: with none of your `repos:` in effect, what is checked out there is what the
environment is working in, not a leftover copy.

Fix the file, then [**restart**](../behavior/restart.md) the environment, or Stop and Start it. The
whole file was set aside when the pod was built, so only a new pod puts it back.

### A name the catalog does not have

The five [catalog names](#names-that-come-from-the-catalog) — `profile:`, an entry in `services:`, a
`use:` in `tools:`, a **value** in `secrets:` and an entry in `secretFiles:` — are not checked when
the file is parsed, because the catalogs are not in your repository. They are checked when the
environment is **composed**, and all five behave the same way: a name its catalog does not have
**refuses the file**, exactly as an unknown key or a bad `homeOverlays` entry does.

Nothing is substituted and nothing is dropped. You do not get an environment running on the default
profile because you mistyped `profile:`, or one missing a sidecar because you mistyped a service
name. An environment either runs on the file you wrote, or it does not run on your file at all —
there is no third state in which it is up and quietly short of what you asked for.

Where the refusal lands is [where every rejection
lands](#validation-and-where-the-errors-show-up): restarting a running environment gets the restart
**refused** with the pod left alone, and creating, starting or resetting brings the environment up in
[recovery mode](../behavior/recovery-mode.md) with the same message as an **error** on its card.

**One refusal names every name that was wrong.** Three mistyped names cost you one message and one
edit, not three restarts. Fix them — the live list is your deployment's, not this manual's, and
[`kc catalog`](cli/kc-catalog.md) prints it from inside the environment — then restart.

**A secret catalog key that has only just been added is the one case that is not a typo**, whether
you name it in `secrets:` or in `secretFiles:`. Those names are checked against the deployment's
live secret catalog, which is synced from the operator's own secret store on an interval rather than
the instant a key is added. A key that genuinely exists can therefore still be refused for a while
after you add it. Nothing is wrong with your file: wait for the sync and restart again, or take it
to whoever runs the deployment. A key that was working does not go missing this way — only removing
it from the store does that.

### A key the catalog is missing

One refusal is **not** your typo. A catalog service may need credentials of its own — the operator
writes them on the catalog entry, as [`secrets`](controller-yaml.md#services), naming keys of the
deployment's secret catalog. If the catalog does not hold one of those keys, selecting that service
refuses your environment on exactly the terms above: a refused restart, or recovery mode on a create,
start or reset.

Your `services:` entry is correct in that case, and re-typing it changes nothing. The message is what
tells you: it names the service and the **missing catalog key**, where a mistyped name's message
names what you wrote. Nothing you can write in this file fixes it — the key has to be added to the
deployment's secret catalog, which is the operator's to do. Dropping the service from your
`services:` list gets your environment back in the meantime.

Only a service you actually **select** can do this to you. A catalog entry short a key that nothing
in your `services:` names costs you nothing.

## Using both files together

`config.yaml` is read once when the pod is built, by the controller.
[`project.yaml`](project-yaml.md) is read every time its automation runs — by `kc project` inside the
pod, by the remote project surface an agent drives from outside, and by the environment itself at pod
start. So the project's setup *is* the environment's setup, defined once:

```yaml
# .kubecoder/project.yaml
projects:
  root:
    setup: uv sync --all-packages
```

Pod start runs that in every checkout that carries a `project.yaml`, so an agent running
`kc project setup` after pulling a change does exactly what pod start does. `config.yaml`'s
[`setup:`](#setup) is left for whatever a project's own setup does not cover.

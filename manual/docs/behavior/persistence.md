# What survives, and what does not

An environment writes to a lot of places, and they do not all live the same length of time. Getting
this wrong is how work gets lost, or how a cache you expected to persist is re-downloaded on every
start.

There are **four lifetimes**, and every path in a running environment has exactly one of them.

| Lifetime | What it means | Examples |
| --- | --- | --- |
| **Shared** | one copy for the whole KubeCoder deployment, seen by *every* environment | your Claude login, `~/.claude`, git identity, shell history, your VS Code Machine settings |
| **Per environment** | this environment's own storage — survives restarts, emptied by a [Reset](lifecycle.md#reset), dies with the environment | `/work`, the home caches, each service's data folder |
| **Per project** | one copy shared by every environment of the same repository | the shared-repository clones |
| **Per pod** | gone the moment the pod is replaced — every Stop, Start and [Restart](restart.md) | `/tmp`, `~/.local`, `~/.kube`, whatever you `apt install` by hand |

## The quick answer

- **Your checkouts and uncommitted work are safe** across a Stop, a Start and a restart. They are
  destroyed by exactly two things: [Reset](lifecycle.md#reset) and
  [Delete](lifecycle.md#delete).
- **Your Claude login and its conversation transcripts are safe against everything**, including
  Delete — they are not part of any environment.
- **Anything you installed into the running container by hand is gone on the next restart.** If you
  want it every time, it belongs in [`packages:`](../reference/config-yaml.md#packages),
  [`setup:`](../reference/config-yaml.md#setup), or a tool sidecar.

## The one home every environment shares

Every environment mounts the **same** home directory — one directory on the host, at
`/home/<user>` inside every pod. It is not part of any environment, so no environment operation can
take it from you: not Stop, not Reset, not Delete.

That is what makes it convenient and what makes it a trap, in the same breath:

- **Convenient** — your Claude login is done once, for every environment you will ever create. So is
  your git identity (`~/.gitconfig`, `~/.git-credentials`) and the global git ignore
  (`~/.config/git/ignore`, to which every environment start adds `__pycache__/` when it is
  missing), your shell dotfiles and your shell history. So are the **VS Code settings you save at
  *Machine* scope** in an attached window: they go into one file here rather than into the
  environment's own VS Code directory, so every environment opens with them and a
  [Reset](lifecycle.md#reset) does not take them away.
- **A trap** — it is genuinely shared. `~/.claude/projects/` holds the conversation transcripts of
  *every* environment, bucketed by working directory, so two unrelated repositories checked out under
  the same folder name land in the same bucket (see
  [what survives a pod restart](sessions.md#what-survives-a-pod-restart)). A file you drop in your
  home directory is visible from every other environment on this KubeCoder.

Anything in the home that is not covered by one of the overlays below resolves here.

## The parts of the home that are *not* shared

Two kinds of directory are carved out of that shared home and given a different lifetime.

### Per-environment: the persistent overlays

These are this environment's own directories, mounted over the shared home. Each one **starts
empty**, survives a pod restart and a Stop → Start, is emptied by a [Reset](lifecycle.md#reset), and
goes away when the environment is deleted.

KubeCoder builds in four, and every environment gets all of them:

| Directory | What it holds |
| --- | --- |
| `.vscode-server` | the VS Code Remote server a [Remote-SSH](ssh.md) window downloads (the big one), so reconnecting does not re-fetch it, trimmed at every start (below), and the extensions every VS Code server of the environment reads — your Machine settings are *not* in here, see above |
| `.vscode-cli-servers` | the servers a [VS Code tunnel](tunnel.md) runs — trimmed at every start, and emptied where your deployment runs no tunnel |
| `.vscode-remote-containers` | the VS Code remote-containers state |
| `.vscode-cli-data` | the identity of a tunnel the environment runs, which is why a restart can come back on [the same tunnel](tunnel.md#stopping-restarting-and-the-reservation-limit) — and why a Reset comes back on a new one; and the [web editor](web-editor.md)'s downloaded servers, trimmed at every start (below), and its token, which a Reset replaces |

Three other sources add to that list, and all four are merged and de-duplicated:

- **the [profile](../reference/config-yaml.md#profile) your environment runs on**: the deployment
  can give a profile directories of its own in
  [`controller.yaml`](../reference/controller-yaml.md#profiles) — typically ones its dev
  container's tools write into, such as a general cache directory — and every environment on that
  profile gets them;
- **your repository**, with [`homeOverlays`](../reference/config-yaml.md#homeoverlays) in
  `.kubecoder/config.yaml`;
- **every catalog toolchain your `tools:` selects**, which declares the persistent directories it
  needs on its own catalog entry — so a toolchain that wants a package-manager cache kept already
  brings it, and you do not have to know which directory that is.

**Tool-specific caches are deliberately not built in.** There is no reserved slot for a language's
global-install directory or a package manager's store: if a toolchain needs one, the toolchain
declares it; if *your* repository needs one, you declare it. Nothing is persisted by accident, and
nothing you have not asked for is masking your home.

**A directory another environment overlays still shows up in yours.** An overlay is mounted *over*
the shared home, so the directory it mounts onto is part of that shared home, and every environment
has it. In an environment that does not declare it, it is an ordinary directory of the shared home —
yours to write in, empty until something writes to it, and seen by every other environment that does
not overlay it. It is not a window into the environment that declared the overlay: that environment
sees its own directory mounted over this one.

The VS Code server directories — the two above and the web editor's downloads in
`.vscode-cli-data` — are **trimmed at every start**. Each keeps at most three servers — the ones the
environment used most recently — and loses every older server and every download left half-finished,
so a window from a VS Code version the environment has not run lately downloads its server again.
Where your deployment runs no [tunnel](tunnel.md), `.vscode-cli-servers` is emptied instead. The
rest of `.vscode-server` is left alone — its extensions and VS Code's own data stay — and so is the
rest of `.vscode-cli-data`, the tunnel's identity and the web editor's token among it.

### Per-pod: `~/.local` and `~/.kube`

Two directories in the home are rebuilt with the pod and belong to nothing outside it.

`~/.local` is **not storage at all** — it is the contents of a KubeCoder-published image, mounted
into the pod by Kubernetes. That is where the Claude Code binary itself lives.

Two consequences:

- It is **replaced from the image every time the pod is built**. Nothing written under `~/.local`
  outlives a restart, and it is not a place to install things into.
- When KubeCoder publishes a new version of that image, an environment picks it up the next time its
  pod is created — a Stop and Start, or a [restart](restart.md).

If you were reaching for `~/.local` to keep a user-level install, use a
[`homeOverlays`](../reference/config-yaml.md#homeoverlays) directory instead, and point the tool at
it.

`~/.kube` holds the [kubeconfig files](../reference/config-yaml.md#the-kubeconfig-grants) KubeCoder
projects for you, and it is built empty on every pod start so its contents are always exactly that:
the files your deployment declares, minus any whose grant is not in effect for this environment. An
ungranted file is **absent** rather than present and empty — there is no placeholder to misread, so
`ls ~/.kube` tells you what you are actually holding. A deployment that declares no kubeconfig at all
leaves the directory empty.

Anything *you* put in `~/.kube` is gone on the next restart, and no other environment ever sees it.
The directory is yours to write in, which is what lets `kubectl` keep its discovery cache.

## `/work` — your checkouts

`/work` is per-environment storage: your primary repository at `/work/<RepoName>`, plus every extra
repository at the path its [`repos:`](../reference/config-yaml.md#repos) entry gives it.

- It **survives** every Stop, Start and restart. A restart never re-clones over a working tree,
  never pulls, never switches branches and never deletes a checkout.
- It is **wiped** by [Reset](lifecycle.md#reset), which then re-clones from scratch, and by
  [Delete](lifecycle.md#delete).

**A repository you need only for the task at hand goes under `/work/scratch/`**, not beside your
checkouts: `git clone <url> /work/scratch/<Repo>`. That is the place for something you clone to
read, to compare against, or to make a one-off change in, and it takes no `repos:` entry. Everything
directly under `/work` reads as one of the environment's own checkouts — to you, to a Claude session
looking around, and to the [session picker](sessions.md#the-picker), which offers every git
repository sitting there as a folder to start in. One level down, it is none of those. The clone
lives on the same storage as the rest of `/work`, so it survives a restart, is there in a
[`kc cexec`](../reference/cli/kc-cexec.md) and on [the file share](../using/files.md), and is wiped
by a Reset. Nothing pulls it and pod start does not run its
[`setup`](../reference/project-yaml.md#setup-build-test-lint); a repository every session of the
environment wants belongs in `repos:` instead.

A repository marked [`shared: true`](../reference/config-yaml.md#repos) is the exception: it is not
a checkout of this environment's own, but **one clone shared by every environment of the same
repository**, mounted in at the path you gave it. Two environments of the same project see the same
files there — a commit made in one is immediately present in the other — and a Reset of either
leaves it alone. That is why it suits big read-only reference repositories and suits nothing you
intend to edit from two places at once.

It is mounted everywhere `/work` is: the dev container, a
[`kc cexec`](../reference/cli/kc-cexec.md) into a tool sidecar, and
[the file share](../using/files.md). The [image builder](../reference/config-yaml.md#imagebuilder)
has no `/work` at all, shared or otherwise — it sees only the context each build streams to it.

## Everything else in the pod

Per-pod, with no exceptions, and therefore gone on every restart:

- `/tmp` and the per-user runtime directory — shared between the dev container and your tool
  sidecars while the pod lives, and empty again after it;
- a tool sidecar's `/dev/shm` (see [`shmSize`](../reference/config-yaml.md#tools));
- **the container filesystems themselves** — anything installed with `apt`, or into `/usr/local`,
  by hand in a shell. The [`packages:`](../reference/config-yaml.md#packages) list is reinstalled on
  every pod start precisely because of this;
- the guidance file KubeCoder renders for the agent, re-rendered from your configuration every start.

## Read this as a table

| | Stop / Start / restart | Reset | Delete |
| --- | --- | --- | --- |
| The shared home (Claude login, git identity, transcripts) | kept | kept | **kept** |
| `/work` — checkouts and uncommitted work | kept | **wiped** | **gone** |
| The per-environment home overlays (caches, VS Code server) | kept | **wiped** | **gone** |
| Catalog service data folders | kept | **wiped** | **gone** |
| Shared-repository clones | kept | kept | kept (they belong to the project) |
| Interactive session records | kept — the sessions come back | **wiped** | **gone** |
| Headless sessions | **lost** (the conversation survives) | lost | gone |
| `~/.local`, `~/.kube`, `/tmp`, hand-installed packages | **lost** | lost | gone |

**Commit or push anything you care about before a Reset.** Nothing in KubeCoder does it for you.

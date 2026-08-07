# Syncing an environment

A running environment was built from `.kubecoder/config.yaml` as that file looked *when the pod was
built*. **Sync** is how you bring the running environment back in line with the file as it looks
**now** — without rebuilding the environment from scratch.

Sync only works on a **running** environment. On anything else it is refused.

## What sync reads

Sync reads `.kubecoder/config.yaml` **from the checkout inside the pod** — the copy under
`/work/<your-repo>/.kubecoder/config.yaml`, on disk, at the moment you ask. It does not fetch the
file from GitHub.

So the edit you want applied has to be *in the pod* first: edit the file in the environment, or pull
your commit into the checkout yourself. Sync never does that for you (see below).

## What sync does to your working tree: almost nothing

This is the part operators most often assume wrongly. Sync is a **light touch**:

- It **clones a repository that your configuration declares but that is not on disk yet.** That is
  the only change it ever makes to `/work`.
- It **never pulls.** A repository that is already checked out is left exactly as it was — clean or
  with hours of uncommitted work in it, sync does not care and does not touch it.
- It **never deletes.** Remove a repository from `repos:` and its checkout stays on disk; sync will
  simply stop caring about it.
- It **never switches branches.** Changing `ref:` does not move an existing checkout — only a
  *fresh* clone follows it (a brand-new environment, or a [Reset](lifecycle.md#reset)).

Your uncommitted work is therefore safe across any sync, in any mode, including the one that
restarts the pod. The operation that *is not* safe for it is [Reset](lifecycle.md#reset).

### One wrinkle: a `shared` repo is cloned, but not yet *there*

A repository marked `shared: true` is not a checkout of its own — it is one clone, shared by every
environment of the project, **mounted** into the pod at the path you gave it. Sync will clone it (it
lives outside `/work`, in a pool the environments share), and it will report it as `cloned` under
that path — but the **mount** only appears when the pod is recreated. That is exactly why the shared
repositories are one of the
[twelve restart-forcing changes](#the-twelve-changes-that-force-a-restart).

So a `partial-sync` that adds a shared repo tells you two true things at once: `<path> — cloned`,
*and* a **left unapplied** line saying *the shared repositories changed*. Look in the pod and there
is nothing at
`/work/<path>` — not an empty directory, nothing at all: that path *is* the mount, and the mount
arrives with the new pod. The clone is done and waiting on the restart to be put in front of you. A
`full-sync` does both in one go.

## The three modes

Some configuration edits can only take effect by **recreating the pod** — a bigger image, a new
port, another service alongside. KubeCoder detects those, and the mode you pick decides what happens
when it finds them.

| Mode | Restart-forcing change pending | Nothing pending |
| --- | --- | --- |
| **`safe-sync`** (the default) | **Refuses.** Nothing is applied, nothing is cloned, the pod is untouched. It tells you which kinds of change are waiting. | Applies what it can (clones missing repos, updates the HTTPS-offload front doors). |
| **`partial-sync`** | Applies everything that does **not** need a restart, and reports the rest as *left unapplied*. The pod keeps running with the old composition. | Same as safe-sync. |
| **`full-sync`** | Applies everything, then **restarts the pod** (stop → start) so the new composition takes effect. | Applies, restarts anyway. |

**Only `full-sync` deletes the pod.** Its restart is *initiated*, not waited for: the call returns
as soon as the restart is under way, and the environment then goes through `stopping` → `starting` →
`running` on its own.

A restart is not free — see [what a restart costs](#what-a-restart-costs) below.

### Where you run it

**From inside the environment**, the mode is a flag:

```sh
kc env sync                       # safe-sync (the default)
kc env sync --mode partial-sync
kc env sync --mode full-sync
```

The full flag reference is [`kc env sync`](../reference/cli/kc-env-sync.md).

**From Telegram**, the same three modes are behind the buttons. Tapping **Sync** on a running
environment fires a `safe-sync`. If that comes back needing a restart, the bot shows you what is
changing and offers the other two:

| Button | Mode |
| --- | --- |
| **Sync** | `safe-sync` |
| **Sync + restart** | `full-sync` |
| **Sync only (no restart)** | `partial-sync` |

**From VS Code**, the way in is the environment's **status-bar indicator** — the one that appears
when the environment reports errors or warnings ([once you are
attached](tunnel.md#once-you-are-attached)). There is no menu or command-palette entry beside it, so
an environment reporting nothing is not syncable from VS Code at all. Clicking the indicator, or
pressing **Sync** on the message shown at attach, always opens the same first dialog, whatever the
environment needs: it names the environment and what it is reporting, quotes the entries, says that
clearing them needs the environment restarted, and offers **Sync** (a `safe-sync`) and **Sync &
Restart** (a `full-sync`).

**Sync** is the one that can come back needing a restart, and the second dialog is how it says so:
it names the kinds of change that are waiting and offers **Sync Without Restart** (`partial-sync`),
**Sync & Restart** (`full-sync`) and **Cancel**, which syncs nothing. **Sync & Restart** in the
first dialog never reaches that second dialog — a `full-sync` is never refused for needing a
restart, and it restarts the environment whether or not anything needed one ([what a restart
costs](#what-a-restart-costs)). Every *other* way a sync can fail — the environment no longer
running, say — is reported as a plain error message naming the cause, never as the second dialog.
Dismissing either dialog syncs nothing.

**From the CLI or from Telegram**, either way you get the list of repositories that were cloned (a
sync that cloned nothing says so), and — after a `partial-sync` — the *left unapplied* line naming
what still needs a restart. **VS Code shows neither.** What a sync started there leaves you with is
the indicator — *KubeCoder: syncing* while it runs, then, if the sync succeeded, rebuilt from the
read that follows it. A sync that failed leaves the entries as they were and is reported with its
cause.

## The twelve changes that force a restart

KubeCoder compares the running pod against a fresh composition of your current configuration, and
reduces both to **twelve** things. A difference in any of them needs the pod recreated.

You are told which ones in one plain sentence — *the exposed ports and the secret mappings changed*
— naming the **kinds** of thing that moved, never the values. These are the names it uses:

| It says | What that covers |
| --- | --- |
| *the profile* | the environment profile — the dev container's image, and its CPU/other resource limits |
| *the memory limit* | the dev container's memory limit |
| *the service sidecars* | the catalog services running alongside you, and which of their ports are exposed |
| *the exposed ports* | the set of ports the environment exposes (a port added, removed, renamed or renumbered) |
| *the secret mappings* | which catalog secrets are projected into the environment |
| *the GitHub access* | the GitHub access level |
| *the tool sidecars* | the tool sidecars — one added or removed, or an edit to one's image, command, args, tty, workingDir, env or resources |
| *the shared repositories* | the set of extra repos marked `shared: true` — adding one, removing one, or flipping the flag on an existing one (a shared repo is mounted into the pod, so the pod's mounts change) |
| *the environment variables* | the plain environment variables the dev container is built with — one added, one removed, or a value edited. Both levels count: your own [`env:`](../reference/config-yaml.md#env) block and the profile's setup-wide one are merged, and the merged set is baked into the pod's spec |
| *the home overlays* | the per-environment home directories mounted over the shared home — a [`homeOverlays`](../reference/config-yaml.md#homeoverlays) entry added or removed, yours or one a selected toolchain brings. They are mounts, so a running pod cannot pick one up |
| *the Kubernetes access* | which kubeconfigs are projected into the environment — the write grants [`capabilities.kubeDevWrite` / `capabilities.kubePrdWrite`](../reference/config-yaml.md#capabilitieskubedevwrite-capabilitieskubeprdwrite) turned on or off |
| *the image builder* | the [`imageBuilder`](../reference/config-yaml.md#imagebuilder) opt-in turned on or off, and — because the deployment sets them and the builder reads them once, at start — the builder's image, its memory limit and the flags it passes to every build |

Everything else is **not** compared at all, so it can never force a restart:

- **repository content** — a `git pull` you did yourself, a new commit, a dirty tree;
- **`cwd`**, **`ref`**, **`setup`**, **`packages`**, **`preamble`**;
- an **ordinary extra repo** — adding or removing a non-`shared` entry under `repos:` changes no
  mount, so it is not a restart-forcing change. (Adding one *is* what makes sync clone it.)
- **`sslOffload`** on a port that already exists — turning the HTTPS front door on or off for an
  existing port is a change to the front Service, not to the pod. Any sync that gets past the
  restart gate applies it, with no restart.

### The trap in that list

Four of those — **`setup`**, **`packages`**, **`preamble`**, **`cwd`** — are *not* restart-forcing,
but they are also **not applied by a sync**. They are read when the pod is **built**: the setup hooks
run, the packages install, and the preamble is read at pod start.

So a `safe-sync` after editing `setup:` reports a clean, successful sync and **changes nothing** —
it is telling you the truth (no restart is *needed*), but it is not what you wanted. To make those
edits take effect, rebuild the pod: **`full-sync`** (*Sync + restart*), or a Stop followed by a
Start.

## What a restart costs

A `full-sync` restart is exactly the Stop + Start pair described in
[the lifecycle page](lifecycle.md) — the same pod deletion, the same rebuild:

- Your **working tree survives** untouched. Nothing under `/work` is wiped by a restart, and neither
  are the environment's own home caches — [what survives, and what does not](persistence.md).
- Your **interactive Claude sessions are restored** — the pod comes back and relaunches them, and a
  session that was working when the restart hit is
  [told to carry on](sessions.md#a-session-interrupted-mid-task-is-told-to-carry-on).
- Your **headless sessions do not survive.** They live in the worker's memory, and the restart takes
  them, along with their logs.
- Everything the pod builds at start — the setup hooks, package installs — **runs again**.
- The **tunnel** comes back on the same environment, and the VS Code extension reopens a panel per
  live session (see [the tunnel](tunnel.md)).

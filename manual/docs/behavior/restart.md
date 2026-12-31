# Restarting an environment

A running environment was built from `.kubecoder/config.yaml` as that file looked *when the pod was
built*. **Restart** is how you apply the file as it looks **now**: KubeCoder re-reads it, checks that
it composes, and rebuilds the environment's pod from it.

Restart only works on a **running** environment. On anything else it is refused.

## It validates before it stops anything

The order is the point:

1. KubeCoder re-reads `.kubecoder/config.yaml` and composes the environment it describes.
2. If that fails — the file does not parse, a key is wrong, it names a
   [catalog name your deployment does not
   have](../reference/config-yaml.md#a-name-the-catalog-does-not-have), the file is not there any
   more — **the restart is refused and nothing is touched.** Your pod is still up, with your sessions,
   your tool containers and your working tree exactly as they were, and the refusal quotes what was
   refused.
3. Only then is the pod replaced: stopped, then built again from the file just read.

So the way back from a configuration that does not work never takes you out of the environment: edit
the file, restart, read the complaint on the pod you are still sitting in, fix it, restart again. The
attempts that are refused cost you nothing. That is the loop [recovery mode](recovery-mode.md) is
built around.

Two other refusals land in the same place, before anything is stopped:

- **The deployment's secret catalog cannot be read, or lacks a key the deployment itself names.** Not
  your file's fault — take it to whoever runs the deployment.
- **The node has no room** — the [admission gate](../reference/controller-yaml.md#nodes), the same
  check a Start makes. The environment's own slot does not count against the cap while it restarts,
  so a node that is full *because of* the environments running on it does not refuse their restarts.
  It can still refuse one where the node is over its cap — more environments holding pods there than
  the cap allows — and the refusal names the node and how many environments it is holding against
  that cap. That is the case for an environment a scheduled timer run started on an [overflow
  slot](timers.md#at-a-full-node-overflow-slots-and-the-wait) above the cap: a restart brings it
  back as an ordinary environment, which needs an ordinary slot, so while the node is still full the
  restart is refused and the environment keeps running as it was. An environment whose project is
  [capacity-exempt](../reference/config-yaml.md#capabilitiescapacityexempt) holds no slot, and its
  restart is never refused for room.

Past that point the pod is gone, and a build that then fails leaves the environment in `error`
carrying the reason, like any other failed build — **Retry** on the card starts it again.

The answer comes back as soon as the restart is under way, not when it is finished: the environment
then goes through `stopping` → `starting` → `running` on its own.

## Checking a file without restarting

[`kc env check`](../reference/cli/kc-env-check.md) runs the same check on a file and stops there —
nothing is stopped, rebuilt or changed, in this environment or any other:

```sh
kc env check .kubecoder/config.yaml
```

A file that composes prints *check passed: `<file>` composes as the configuration of
`<owner>/<repo>`* and exits **0**. A file that does not prints *check refused:* with the complaint
a refused restart would quote, the full composition error under it, and exits **3** — as does a
deployment whose secret catalog cannot be read.

The file need not be this environment's own. It is checked as the configuration of the repository
it belongs to: the git checkout it sits in, as that checkout's `origin` remote names it. So a clone
of another repository can be checked before any environment restarts on it. A file in no git
checkout, or in one whose `origin` names no `owner/repo`, is refused before anything is sent, and
exits **1**.

A pass is about the file alone. A restart can still be refused for the two things a check does not
look at: the environment has to be running, and its node has to have room.

## What it reads

Restart reads `.kubecoder/config.yaml` **from the checkout inside the pod** — the copy under
`/work/<your-repo>/.kubecoder/config.yaml`, on disk, at the moment you ask. It does not fetch the
file from GitHub.

So the edit you want applied has to be *in the pod* first: edit the file in the environment, or pull
your commit into the checkout yourself. A restart never does that for you.

## What it does to your working tree: almost nothing

The new pod is built exactly as a [Start](lifecycle.md#start) builds one, and that build is a light
touch on `/work`:

- It **clones a repository that your configuration declares but that is not on disk yet.** That is
  the only change it ever makes to `/work`.
- It **never pulls.** A repository that is already checked out is left exactly as it was — clean or
  with hours of uncommitted work in it, the restart does not care and does not touch it.
- It **never deletes.** Remove a repository from `repos:` and its checkout stays on disk; the
  environment simply stops caring about it.
- It **never switches branches.** Changing `ref:` does not move an existing checkout — only a
  *fresh* clone follows it (a brand-new environment, or a [Reset](lifecycle.md#reset)).

Your uncommitted work is therefore safe across a restart. The operation that *is not* safe for it is
[Reset](lifecycle.md#reset).

A repository marked `shared: true` is not a checkout of its own — it is one clone, shared by every
environment of the project, **mounted** into the pod at the path you gave it. The restart clones it
if the pool has not got it yet, and the new pod carries the mount, so it is there at
`/work/<path>` when the environment comes back.

## Everything else in the file takes effect too

There is nothing to choose and no half-measure: the pod is composed from scratch, so a restart
applies **whatever the file now says** — the profile, the services, the ports and their HTTPS front
doors, the projected secrets and secret files, the tool containers, the environment variables, the
home overlays, the capabilities, the image builder. What the pod does at start —
[`packages:`](../reference/config-yaml.md#packages), each checkout's
[`project.yaml`](../reference/project-yaml.md#setup-build-test-lint) setup,
[`setup:`](../reference/config-yaml.md#setup), the preamble — runs again, with its current values.

The one thing a restart does not apply is
[`ref`](../reference/config-yaml.md#only-a-fresh-clone-follows-ref) on a checkout that already
exists. Switch that branch yourself with `git`.

Nothing else reaches a running environment. Any edit to `.kubecoder/config.yaml` waits for a restart,
yours or [one KubeCoder makes itself](#when-kubecoder-restarts-it-for-you) — or for a Stop and a
Start, or a [Reset](lifecycle.md#reset), which build a pod the same way.

## Where you run it

**From inside the environment:**

```sh
kc env restart
```

It asks nothing and fires immediately — and the pod it recreates is the one your shell is in, so the
command takes its own session down with it. A refusal is printed with the controller's own wording:
what was wrong, and the detail under it. The full reference is
[`kc env restart`](../reference/cli/kc-env-restart.md).

**From Telegram**, **Restart** on a running environment's card asks *Restart `<name>`?* and names the
price — the pod is recreated and the sessions running in it are lost. **Yes, restart** does it,
**« Back** cancels. The dialog turns back into the environment's card, which then follows it through
`stopping` → `starting` → `running`. A refusal is reported in the same message, and the environment
carries on running.

**From VS Code**, press `F1` and pick **KubeCoder: Restart Environment**. It asks first: a dialog
naming the environment and saying what the restart costs — the configuration is re-read and the pod
recreated, this window loses its connection, and the sessions running in the pod end. **Restart**
does it; Cancel, Escape and dismissing it do nothing at all. The entry is there whatever the
environment is reporting, including nothing at all. A refusal comes back as a message naming what
was wrong, and the environment carries on running.

The environment's **status-bar indicator** is a second way in, with a dialog of its own. It appears
only when the environment reports errors or warnings ([once you are
attached](tunnel.md#once-you-are-attached)), so it is not there for a healthy environment, nor for
one whose indicator is only showing that its start-up setup is still running. Clicking the indicator,
or pressing **Restart** on the message shown with it, opens a dialog that also names what the
environment is reporting and quotes the entries. Anything else — Cancel, Escape, dismissing it — does
nothing at all.

While a restart started **from the indicator** runs, it reads *KubeCoder: restarting*. When the
restart ends, however it ends, the indicator goes back to showing what the environment reports at
that moment; a refusal is reported as a message, and the entries it was standing on are left
standing. A restart started from the palette entry leaves the indicator alone.

The palette carries one more environment command, **KubeCoder: Stop Environment**, which asks for
confirmation and then stops the environment — the same thing
[`kc env stop`](../reference/cli/kc-env-stop.md) does from a shell in the pod. Starting it again is
Telegram's job.

## When KubeCoder restarts it for you

KubeCoder restarts running environments itself for two reasons, both at the moment KubeCoder comes
back from a restart of its own:

- **KubeCoder was updated, or the deployment's configuration changed.** Every running environment
  restarts.
- **A secret the environment holds has changed** — a variable from
  [`secrets:`](../reference/config-yaml.md#secrets), one your deployment gives every environment, the
  GitHub token, a [kubeconfig](../reference/config-yaml.md#the-kubeconfig-grants), a service's own
  credentials, the password of the [file share](../using/files.md). The pod reads these once, when it
  starts, so only a new pod has the new value. The environments that hold the changed secret restart
  and the others stay up. A file from [`secretFiles`](../reference/config-yaml.md#secretfiles) follows
  the change on its own and restarts nothing.

It can come at any hour, and no message announces it. It costs what a restart of your own costs
(below), with one difference: **your file is not checked first.** The pod is built from
`.kubecoder/config.yaml` as it is at that moment, so an edit you had not applied yet takes effect with
it, and a file KubeCoder refuses brings the environment up in [recovery mode](recovery-mode.md).
Editing the file is never what sets such a restart off.

An environment that cannot be started again, because its node has no room for instance, is left in
`error`, and its card says that it could not be restarted for the new KubeCoder version or for a
changed secret. Start it once the cause is gone. An environment that a scheduled timer run started on
an [overflow slot](timers.md#at-a-full-node-overflow-slots-and-the-wait) is stopped instead of
restarted, and one that is busy with another operation at that moment is passed over: Stop it and
Start it yourself.

## What a restart costs

A restart is exactly the Stop + Start pair described in [the lifecycle page](lifecycle.md) — the same
pod deletion, the same rebuild:

- Your **working tree survives** untouched. Nothing under `/work` is wiped by a restart, and neither
  are the environment's own home caches — [what survives, and what does not](persistence.md).
- Your **interactive Claude sessions are restored** — the pod comes back and relaunches them, and a
  session that was working when the restart hit is
  [told to carry on](sessions.md#a-session-interrupted-mid-task-is-told-to-carry-on), as is one that
  [asked to be nudged](sessions.md#a-session-can-ask-to-be-nudged-before-a-restart-it-expects)
  ahead of it.
- Your **headless sessions do not survive.** They live in the worker's memory, and the restart takes
  them, along with their logs.
- Everything the pod builds at start — package installs, each checkout's project setup, the setup
  hooks — **runs again**.
- Anything you installed into the container by hand is **gone**.
- The **tunnel**, where the environment has one, comes back on the same environment, and the VS Code
  extension reopens a panel per live session (see [the tunnel](tunnel.md)).

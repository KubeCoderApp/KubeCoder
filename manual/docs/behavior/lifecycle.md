# Stopping, resetting, deleting

Five verbs move an environment around. Three of them are safe, one destroys the work in the pod, and
one destroys the environment. They are easy to mix up, so start here:

| Verb | What it destroys | What survives |
| --- | --- | --- |
| **Stop** | the pod | everything on disk: your checkouts, your uncommitted work, the environment's address, its identity |
| **Start** | nothing | everything |
| **Kill** | the pod — **ungracefully** | everything on disk (Kill is Stop without the manners) |
| **Reset** | **your working tree** — every checkout under `/work` and every uncommitted change in it | the environment itself: same id, same name, same address; its caches; the shared repositories |
| **Delete** | **the whole environment** — pod, working tree, address, secrets, identity | nothing *of the environment* |

Only **Reset** and **Delete** take work away from you, and neither is reversible. Everything else can
be undone by doing the opposite.

None of the five touches the **shared home** — the one home every KubeCoder environment mounts, where
your Claude login, its conversation transcripts and your git identity live. It is not part of any
environment, so no environment operation can take it from you.

## Stop

A graceful pod teardown. The pod is asked to shut down, gets its usual grace period, and goes away.

Kept: the working tree (**all** of it — checkouts, uncommitted changes, build output), the
environment's Service and load-balancer IP, its secrets, its identity and display name. A stopped
environment costs a slot on the disk but not on the node — it holds no CPU and no memory, and it
does not count against the environment cap.

Your Claude sessions die with the pod, because they are processes in it — but the *record* of the
interactive ones is durable, and they come back on the next Start (see [sessions](sessions.md)).

## Start

Rebuilds the pod for a stopped environment. It is the same build path a brand-new environment goes
through, minus the parts that are already done:

- it re-reads `.kubecoder/config.yaml` **from the checkout on disk** and composes the pod from it,
  so a configuration edit you made while it was stopped takes effect now;
- it clones any repository your configuration declares that is not on disk yet — and, as always,
  never pulls and never deletes one that is;
- it runs the setup hooks and installs the packages again;
- it restores the interactive sessions from the registry;
- it keeps the environment's existing credentials, so anything holding the environment's tokens
  keeps working.

There has to be room on the node for it: a Start is refused if the environment cap is full, exactly
as a create is. Starting an environment that is already running does nothing.

## Reset

**Reset wipes your working tree.** It deletes everything under the environment's `/work` — every
checkout, and with them every uncommitted change, every untracked file, every build artifact — and
then rebuilds the environment from scratch under the same identity: fresh clones from GitHub, setup
hooks, the lot.

It also clears the worker's private state, so the environment comes back with **no sessions** (the
interactive registry is part of what is wiped).

What Reset keeps: the environment's id and display name, its address, its secrets, its
per-environment home caches (the package and editor-server caches KubeCoder keeps across restarts),
the service data folders, and the shared repository clones (they live outside `/work`). The shared
home is untouched, so your Claude login and its conversation transcripts survive a Reset as they
survive everything else.

**Reset is only permitted on a stopped environment.** A running one is refused — as is an
`error`ed one, and one in any transitional state. That is deliberate: the one destructive operation
in the set requires you to have deliberately stopped the environment first, so it cannot be reached
in one tap from a pod that is doing work. Stop it, then Reset it. An `error`ed environment has no
Stop — [Kill](#kill) it instead: that lands it on `stopped` too, and Reset opens up there.

Reach for Reset when the checkout is beyond saving — a wrecked tree, a corrupted dependency
directory, a repository you would rather re-clone than repair. **Commit or push anything you care
about first.** Nothing in KubeCoder does that for you.

## Kill

The force escape hatch. Kill deletes the pod **immediately, with zero grace** — no shutdown, no
cleanup, no chance for anything in the pod to write anything out.

It exists for two situations. The first is an environment **wedged in a transitional state** — stuck
`stopping`, stuck `starting`, stuck `provisioning` — that a graceful Stop cannot clear, because the
graceful path is exactly what is failing. Kill removes the pod anyway and the environment converges
to `stopped`, from where you can Start it, Reset it, or Delete it.

The second is an environment in **`error`**. It has no Stop, and [Reset](#reset) — the repair for the
wrecked checkout that usually put it there — is offered only on a `stopped` environment. Kill is the
road between the two: Kill it, then Reset it.

Kill destroys nothing on disk: the working tree, the Service, the IP, the secrets and the identity
are all left alone. It is Stop with the grace period set to nothing.

It also **records the same intent as a Stop**, and that intent wins over whatever the environment
was doing: once the pod is gone, a killed environment reads **`stopped`** — including one that was
in `error` when you killed it. You get the stopped controls (Start, Reset, Delete), not Retry. What
Kill does *not* do is throw the failure away: what KubeCoder wrote down — a start that failed, or a
pod it saw go away without being asked — stays on the environment, so you may still see that
explanation on its card while it sits there stopped. What it can only read off the pod as it stands,
like the reason for a restart, goes when the pod does.
[Errors and warnings](#errors-and-warnings) draws that line.

What KubeCoder wrote down is dropped the **moment you Start it** (or Reset it) — up front, not held
back until the build works. So a Start that fails does not leave the old explanation sitting there:
you get whatever *that* attempt recorded instead, and a Start that works leaves no failure behind.
It does not necessarily leave the card empty, though — warnings are their own matter, covered
below.

Because the pod gets no shutdown, the environment has no chance to shut anything down cleanly on the
way out. Its VS Code **tunnel reservation** is not a casualty of that, though: KubeCoder reclaims it
from the controller side on the same ten-minute schedule whether you Stop or Kill (see [the
tunnel](tunnel.md#stopping-restarting-and-the-reservation-limit)), so a Kill orphans nothing there. A
zero-grace removal is still abrupt — reason enough to prefer a plain Stop when the graceful path is
working.

## Delete

Full teardown. The pod, the working tree, the Service, the load-balancer IP, the secrets and the
environment's identity all go. There is nothing left to Start, and nothing to recover: **an
environment you delete is gone.**

Deleting an environment that is already gone is treated as success, not as an error.

## Errors and warnings

Alongside its status, an environment reports the problems it knows about — a list you read on its
card in Telegram. Every entry is one of two kinds, and the line between them is exactly this:

- an **error** means the environment **cannot start** — a build that failed, a pod that terminated
  for good. Whenever an environment reads `error`, there is an error on that list saying why; the
  status no longer turns up with nothing behind it.
- a **warning** is everything else. The environment is *running*, and there is something about it
  worth knowing: leftover repository copies sitting on disk (when an environment *starts* with
  copies left behind, the bot also posts a message of its own about them, carrying a
  [Clean up button](../using/telegram.md#messages-the-bot-sends-on-its-own)), a pod that
  restarted without being asked to — an out-of-memory kill, say — or a name in
  `.kubecoder/config.yaml` that its catalog did not have, which the environment
  [started without](../reference/config-yaml.md#a-mistyped-catalog-name). Warnings show on a
  running environment, which is the point of having them: nothing else would mention it.

  That last kind is worth reading rather than skimming past. "Running" is not the same as "doing
  what you asked for": an environment that came up without a secret, on a substituted profile, or
  minus a service is running *degraded*, and the warning is the only thing that says so.

Errors are listed ahead of warnings, so the thing stopping the environment is never buried under
the things that are not.

Those two words are about **severity**. How long an entry lasts is a separate question, and it
turns on where the entry came from rather than on how serious it is.

Most are **written down when they happen** — a start that failed and why, a pod that went away
without KubeCoder asking — and those carry the time they happened. They stay until the next Start
or Reset clears them, as [above](#kill); a Kill does not, which is why a stopped environment can
still tell you what went wrong.

The rest are **read from the environment as it stands right now** — the leftover copies, a pod
restart — and are worked out afresh every time you look, so they stop being reported the moment
they stop being true. Clean the copies up and that warning is gone the next time you look; a
restart warning goes when the pod is replaced, on the next Stop and Start, or a Reset.

Those carry no time, and that is the tell: an entry with no time on it is one KubeCoder is working
out as you read the card, whatever its severity — errors included.

## The statuses, and where the controls live

None of these five verbs is a `kc` command — they act *on* the environment from outside it. You
drive them from Telegram (or against the controller's API directly). Which buttons the bot offers
depends on the status:

| Status | What it means | Controls |
| --- | --- | --- |
| `running` | pod up and ready | Sessions, tunnel, **Sync**, **Stop**, **Delete**, Rename |
| `stopped` | no pod, everything on disk | **Start**, **Reset**, **Delete**, Rename |
| `provisioning` / `starting` | a pod is being built | **Kill**, **Delete**, Rename |
| `stopping` | the pod is going away | **Kill**, Rename |
| `deleting` | teardown under way | **Delete** (re-trigger) |
| `error` | the last build failed, or the pod was lost | **Retry**, **Kill**, **Delete**, Rename |

**Retry is a Start.** An environment lands in `error` when a build fails (a
`.kubecoder/config.yaml` KubeCoder cannot build from, a clone that would not clone) or when its pod
goes away without KubeCoder asking — an eviction, a node drain, a `kubectl delete pod`. KubeCoder
deliberately **never recreates
the pod for you**: it tells you, and waits — and a pod lost that way is not a silent `error`, the
card says what happened to it. Fix what broke, then Retry — the recorded error is dropped as the
Retry starts, and the environment converges to `running` if the build works, or back to `error` —
carrying *that* attempt's explanation — if it does not.

A [mistyped catalog name](../reference/config-yaml.md#a-mistyped-catalog-name) is **not** one of the
things that lands an environment here. It builds without whatever the name was for and comes up
`running`, carrying a warning rather than an error — so there is nothing to Retry, and a restart is
what applies the correction once you have made it.

**When a Retry cannot fix it.** If the build keeps failing because the *checkout itself* is wrecked —
a malformed `.kubecoder/config.yaml` in the repository, say — the operation you want is [Reset](#reset),
and Reset is offered only on a `stopped` environment. **Kill** is how you get there from `error`: it
lands the environment on `stopped`, keeping everything on disk, and Reset takes it from there.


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
in one tap from a pod that is doing work. Stop it, then Reset it.

Reach for Reset when the checkout is beyond saving — a wrecked tree, a corrupted dependency
directory, a repository you would rather re-clone than repair. **Commit or push anything you care
about first.** Nothing in KubeCoder does that for you.

## Kill

The force escape hatch. Kill deletes the pod **immediately, with zero grace** — no shutdown, no
cleanup, no chance for anything in the pod to write anything out.

It exists for one situation: an environment **wedged in a transitional state** — stuck `stopping`,
stuck `starting`, stuck `provisioning` — that a graceful Stop cannot clear, because the graceful
path is exactly what is failing. Kill removes the pod anyway and the environment converges to
`stopped`, from where you can Start it, Reset it, or Delete it.

Kill destroys nothing on disk: the working tree, the Service, the IP, the secrets and the identity
are all left alone. It is Stop with the grace period set to nothing.

It also **records the same intent as a Stop**, and that intent wins over whatever the environment
was doing: once the pod is gone, a killed environment reads **`stopped`** — including one that was
in `error` when you killed it. You get the stopped controls (Start, Reset, Delete), not Retry. What
Kill does *not* do is throw the failure away: the environment keeps the error text it last recorded,
so you may still see that explanation on its card while it sits there stopped.

That text is dropped the **moment you Start it** (or Reset it) — up front, not held back until the
build works. So a Start that fails does not leave the old message sitting there: you get whatever
*that* attempt recorded instead, and a Start that succeeds leaves the environment clean.

Because the pod gets no shutdown, the things the environment does *on the way out* do not happen —
notably the tunnel's clean deregistration. That is the price of the escape hatch; it is not a reason
to avoid it when you need it, and it is a reason not to use it as a routine Stop.

## Delete

Full teardown. The pod, the working tree, the Service, the load-balancer IP, the secrets and the
environment's identity all go. There is nothing left to Start, and nothing to recover: **an
environment you delete is gone.**

Deleting an environment that is already gone is treated as success, not as an error.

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
| `error` | the last build failed, or the pod was lost | **Retry**, **Delete**, Rename |

**Retry is a Start.** An environment lands in `error` when a build fails (a bad
`.kubecoder/config.yaml`, a clone that would not clone) or when its pod goes away without KubeCoder
asking — an eviction, a node drain, a `kubectl delete pod`. KubeCoder deliberately **never recreates
the pod for you**: it tells you, and waits. Fix what broke, then Retry — the recorded error is
dropped as the Retry starts, and the environment converges to `running` if the build works, or back
to `error` — carrying *that* attempt's explanation — if it does not.

### An errored environment cannot be Reset from Telegram

If a Retry keeps failing because the *checkout itself* is wrecked — a malformed
`.kubecoder/config.yaml` in the repository, say — Reset is the operation that would fix it. **The
bot cannot get you there**, and the reason is visible in the table above: an `error`'d environment
offers **Retry, Delete, Rename**, and **Reset only ever appears on a `stopped` environment**. There
is no Stop button on the error card, and no Kill button either.

And you cannot reliably catch it in passing, either. Retry moves the environment to `starting`, whose
keyboard *does* carry **Kill** — but a build that fails on a bad manifest fails in **milliseconds**,
so in the ordinary case the environment is back in `error` before the screen has finished redrawing.
There is nothing to tap.

So, for a wrecked checkout, the road from Telegram is **Delete and recreate**. That is a real cost —
you lose the environment's id, its display name, its address, and its per-environment caches — but the
working tree was going in the bin either way, and everything on the *shared* home (Claude's login, its
conversation transcripts) is untouched by a Delete.

If you drive the controller's API directly, there is a shorter way: a **kill** is accepted on an
errored environment and lands it on `stopped`, from where Reset is available. The bot simply does not
offer that button today.

**When the `starting` window *is* long enough to use.** Kill is reachable whenever a bring-up actually
takes time, and two ordinary things make it do so:

- **A slow or hung build** — a large image pull, a pod that never goes ready. It sits in `starting`
  indefinitely, and Kill is exactly the button for it. This is what Kill was built for.
- **A queued build.** Builds run on a small pool, so a Retry can wait behind other environments'
  bring-ups — a cold clone runs for minutes — while yours shows `starting` and offers Kill the whole
  time.

If you do catch it, Kill lands you on `stopped` and Reset opens up. Just do not *plan* on it: whether
that window exists is a property of how busy the controller is, not of your environment.


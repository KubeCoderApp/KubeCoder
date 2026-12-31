# The upgrade roll — a starting controller restarts every running env that is behind (D156)

Deploying a new KubeCoder version **restarts all running environments**. That is a hard rule, not a
best effort: the controller↔worker surface has no backwards compatibility by policy
([change discipline](../../../docs/conventions/change-discipline.md)), so an env pod running a stale
worker against a newer controller is a **broken** env, and leaving it up is a lie. It has two
bounded exceptions, and both are loud: an env with a job in flight, which gate 3 skips (below), and
the triple fault where the metadata store itself cannot record the failure
([upgrade-roll-failures.md](upgrade-roll-failures.md)). Everything the
worker ships propagates by that one pod recreate
([worker-delivery.md](../kubernetes/worker-delivery.md)), so nothing else needs a propagation
mechanism of its own. What the pass does when an env *cannot* be rolled is
[upgrade-roll-failures.md](upgrade-roll-failures.md). An env whose pod carries a timer overflow
lease is stopped rather than restarted, and leaves no stale worker running either (below).

**The same pass restarts an env that is behind on a secret**: one whose pod started with another
value than the cluster holds now. Which values count, and how the pass compares them without keeping
them, is [secret-checksums.md](../kubernetes/secret-checksums.md) (D312). It is one roll with two
reasons (`RollReason`): the same gates, the same stop → start and the same failure posture, with only
the words of its log lines and recorded errors apart. An env behind on both restarts once, for the
version, and one that is current on both stays up.

The whole feature is one boot pass — **compare and roll** (`upgrade_roll.py`) — run once at startup
after the watch has warmed the live cache, and run **behind uvicorn's socket bind**: the lifespan
spawns it rather than awaiting it, so the controller answers on `:8080` within seconds of process
start while the O(fleet) walk proceeds in the background. Where it sits, and why that ordering is a
correctness requirement, is [startup-and-daemons.md](../architecture/startup-and-daemons.md).
Stopped envs stay stopped and pick the new version up on their next start, since the pod composed
then carries the current id by construction.

Running behind the bind is a deliberate trade, not a free one: until the walk reaches an env, the
**new** controller is serving over a pod that still runs the previous deployment's worker — exactly
the skew the pass exists to close. That window is bounded by the walk and is loud in the log. The
alternative it replaces is unbounded: a boot that spends minutes with the port shut is a boot the
kubelet can kill, and a controller that never goes Ready leaves the *old* one serving the whole
fleet indefinitely ([deploy-hazards.md](../../../docs/operations/deploy-hazards.md)).

## The deployment identity, and the stamp

| | |
| --- | --- |
| **Where it comes from** | The chart stamps the controller's *pod template* with a `deployment` annotation whose value is the checksum of `controllerConfig` (KubeCoderDeploy's `chart/templates/controller-deployment.yaml`). Two renders of one commit carry the same id, and it moves, rolling the controller pod with it, exactly when `controllerConfig` does: with every Build-Main pin commit, since the worker and vsix pins live inside it, and with every promotion of one ([deploy-operations.md](../../../docs/operations/deploy-operations.md)). |
| **How the controller reads it** | One Downward API env var, `KUBECODER_DEPLOYMENT_ID ← fieldRef: metadata.annotations['deployment']`, resolved once at startup into `Settings.deployment_id` and never re-read. The value is **opaque** — compared, never parsed, carried verbatim. |
| **The stamp** | `PodComposer` writes it onto **every** env pod as the controller-internal annotation `kubecoder.local/deployment-id` (`DEPLOYMENT_ID_ANNOTATION`). It is **not** a wire contract: this pass and the projection's stale-worker warning ([issues-channel.md](../state/issues-channel.md#live-producers)) read it, and it says nothing about the environment's own configuration. |
| **How the pass reads it back** | Off the **live cache** — `LivePod.deployment_id`, lifted by the same `live_pod_from_obj` extraction the watch uses. It costs no k8s read; `None` when the pod carries no stamp. |

Comparing, rather than rolling unconditionally on every controller start, is what makes the pass
**idempotent**. A controller that starts on an unchanged `controllerConfig` reads the **same** id —
after an OOM, a crash-loop or an in-place container restart, and equally in a new pod from a node
roll or from a sync that left `controllerConfig` alone — and restarts only the envs with a changed
secret, once per change, since the new pod carries the checksums of what it started with. An
unconditional roll would amplify a crash-looping controller into repeated mass env restarts.

## The predicate — exactly which envs are rolled

An env is rolled **iff all five** gates hold (`UpgradeRollService._roll_one`):

1. **Its pod is alive** — present, not terminating, not a failed corpse, via the one
   `live.pod_liveness` predicate, read off the warmed cache.
2. **Its recorded op is a bring-up op** (`create` | `start` — `BRINGUP_OPS`, the same set the
   stuck-env pass uses).
3. **No async job is in flight for it** (`EnvironmentService.job_in_flight`).
4. **It is behind** (`_behind`): its pod's stamped id differs from the controller's own, or, where the
   id is current, its pod started with another value of a secret than the cluster holds now. A
   **missing** stamp counts as **stale**, so an unstamped pod is rolled and the log says `unstamped`
   rather than printing an empty old id.
5. **Its record is the env's own, not a stand-in** — `quarantinedAt` is unset
   ([metadata-repair.md](../state/metadata-repair.md)).

**What gate 4 judges is read right after gate 1, ahead of the record.** Comparing secrets takes reads
of the cluster while the socket is open, so the gates that say what the env is doing now come after
those reads: a stop that lands meanwhile is seen, and the pass does not start the env again.

What falls out of the gates:

- **Nothing pod-less, terminating or dead is rolled** (gate 1): there is no stale worker in any of
  those, and whatever replaces the pod later is composed under the current id — an env whose
  bring-up died with the previous controller process belongs to the [stuck-env
  pass](stuck-env.md). **And an env converging down is never re-driven** (gate 2), because a roll
  that "restarted" an `op=stop` or `op=delete` env would fight the very teardown it is under.
- **An env in `error` whose pod is still alive IS rolled** (gates 1 and 2 both hold — `error` is a
  recorded error under a bring-up op, not an op of its own). Its status is `error`
  ([status-derivation.md](../state/status-derivation.md)) but a live pod means a live, **stale**
  worker, the exact skew this pass closes — and nothing else would ever replace that pod, since a
  `/start` against a live same-named pod leaves it in place
  ([imperative-client.md](../kubernetes/imperative-client.md)). `stop()` removes it — dropping the
  recorded error with it (clear rule 4) — and `start()` re-drives.
- **Except when the error is the poison-record repair's own** (gate 5). The bullet above is exactly
  what makes such an env reachable, and re-driving it off a reseeded record would tear down a
  running pod to clone a `repo` nobody read — with the roll's own `stop()` taking the quarantine
  issue away on the same boot the baseline raised it. It is skipped instead, loudly, and only an
  operator-issued op clears the marker ([metadata-repair.md](../state/metadata-repair.md)).
- **Gate 3 is the invariant's one exception.** The pass runs with the socket already open, so a
  mutating surface-① op the operator issues against an env the walk has not reached yet still holds
  that env's job slot when the walk arrives. Gate 3 is judged *before* gate 4 and stays there: an env
  with a live job is never rolled, however far behind it is. Being behind only decides **which** skip
  it is — a current env is skipped quietly, one that is **behind** keeps its old pod and is loud
  ([upgrade-roll-failures.md](upgrade-roll-failures.md)). **This pass never re-drives an env it
  skipped**: it does not come back, and a bare `start()` against a live same-named pod leaves it in
  place, so that env keeps the old pod until it is **stopped and then started** — the remedy the
  warning itself carries — or until the next controller boot's roll reaches it.

## A leased env is stopped, not rolled

A pod carrying the timer overflow lease (`kubecoder.local/overflow-lease`,
[runs.md](../timers/runs.md#a-scheduled-run-may-start-above-the-cap-on-a-lease-d283)) belongs to a
run, and at boot no run is in flight: a controller restart ends each one
`failed / controller-restarted` and nothing resumes it. So no boot path ever restarts a leased env,
and two steps stop it instead:

- **The startup pass**, `UpgradeRollService.stop_leased`, awaited in the lifespan after the cache
  has warmed and `departure.close_boot_window()`, before the stuck-env loop starts and the roll is
  spawned ([startup-and-daemons.md](../architecture/startup-and-daemons.md)). It walks every pod
  object in the cache, corpses included, and gives each env whose pod carries the lease a plain
  `EnvironmentService.stop`, whatever its stamp and its sessions. It skips a terminating pod
  (already going), an env under `op=delete` (its teardown's) and a quarantined env, which it logs
  at warning instead: a stop would clear the poison-record repair's error. One env's failure is
  logged and the pass moves on. Awaited rather than spawned, it closes the window in which a prompt
  run admitted through the opened socket could pick a leased env the pass then stops.
- **The roll**, for a leased pod that is behind and that it still reaches — that startup stop
  failed. The lease check sits after gate 5, where the roll would restart: the env gets the roll's
  tear-down (stop, then the force-Kill escalation, an error recorded if both fail) without the
  `start()`, logged at warning and counted as `lease-stopped`. A pod the startup pass already
  stopped reads `op=stop` to the roll and is a gate-2 skip.

Neither stop lists sessions or records anything on the lease's timer, and no message goes out: an
announcement would be a first sighting at the bot's reconnect, which never announces.

## The roll goes through `stop` → `start` — and that is load-bearing

**Restart = `EnvironmentService.stop()` then `EnvironmentService.start()`** — the same composite
`EnvironmentService.restart` fronts with validation ([restart.md](restart.md)). The roll may adopt
that primitive or keep driving the two halves itself; its stop→start and guard semantics are
unchanged either way. What is not optional is the shape: never a raw pod delete. That is not a
convenience — it is the pod-delete rule
([departure.md](departure.md)) satisfied by its option **(a)**. `stop()` records `op=stop` *before*
it deletes the pod, and `set_op` is the pod-alive marker's one clearer, so by the time the pod goes
away the env holds no evidence and the departure detector reads a rolled pod as a **commanded**
departure rather than an eviction. Without it the roll would flag every healthy env it rolled
`error`.

> **Every pod removal this pass performs — including the force-Kill escalation — preserves that
> property, because every one of them goes through `EnvironmentService`, and every op there records
> itself first.** A future change to any pod path must not break this.

The bring-up `start()` submits runs asynchronously on the existing executor and rides the old pod's
termination grace exactly as a `restart` does (`create_pod`'s being-deleted 409 →
`wait_for_pod_gone` → recreate). The pass returns as soon as the ops are issued.

## Fail-soft: the missing-id fallback

A subscripted `metadata.annotations['deployment']` fieldRef whose key is missing resolves to `""`
and the pod still starts, so a dropped or renamed chart annotation arrives as a **blank** id — and a
blank id would equal every *other* blank id, i.e. roll nothing, forever. An absent **or blank**
`KUBECODER_DEPLOYMENT_ID` therefore falls back to a fresh per-process id, loudly, degrading the
guarantee to "roll every env on every controller start": wasteful, but never stale. The coupling can
degrade into **over-rolling; it cannot silently degrade into a missed roll.**

## Visibility: logging, plus the state the ops already publish

There is **no new notification surface** — no contract change and nothing a client has to learn. The
roll rides the normal `stop` / `start` ops, whose per-env state changes already reach every
subscriber, and the failure path rides the same `error` status; both go through the reconciler
chokepoint ([change-reconciler.md](../surfaces/change-reconciler.md)). The log carries the rest. Each
rolled env gets a line with the reason and what shows it: for a new deployment the old stamp (or
`unstamped`) and the new one, for a changed secret the `<Secret>/<key>` of each changed value. Each
failed env gets one too, and each env left behind a warning. One **summary** names the deployment id
and the counts by reason class — with ", N restarted for a changed secret (named above)", counted
apart from the envs rolled for the version, and ", N stopped instead (their pod carried a timer
overflow lease)" where there were any. It is emitted even when nothing rolled, because "the pass
rolled nothing" must be distinguishable from "the pass never ran".

## Exactly one controller runs the pass

The Deployment rolls under `strategy: Recreate` (D141,
[deploy-operations.md](../../../docs/operations/deploy-operations.md)), so the outgoing controller
is terminated before the incoming one starts and a deploy cannot put two boot passes against the
same fleet. That is what lets the pass run straight off the socket bind with no leader election in
front of it — the controller has none.

# The upgrade roll — a new KubeCoder version restarts every running env (D156)

Deploying a new KubeCoder version **restarts all running environments**. That is a hard rule, not a
best effort: the controller↔worker surface has **no backwards compatibility** by policy (clean
breaking changes on internal interfaces — [change discipline](../../../docs/conventions/change-discipline.md)),
so an env pod running a stale worker against a newer controller is a **broken** env, not a working
one. Leaving it up is a lie.

Everything the worker ships propagates by that one pod recreate — including the embedded env
`CLAUDE.md` template (`worker/internal/claudemd/templates/`, `//go:embed`): the new pod mounts the
new worker ImageVolume and the template is re-rendered at setup. Template propagation therefore
needs **no mechanism of its own**.

**Stopped envs stay stopped** and pick the new version up on their next start — the pod composed then
carries the current id by construction.

The whole feature is one boot pass: **compare and roll** (`upgrade_roll.py`).

## The deployment identity, and the stamp

| | |
| --- | --- |
| **Where it comes from** | The chart stamps the controller's *pod template* with `deployment: <UTC helm-render timestamp>` (`charts/kubecoder/templates/controller-deployment.yaml`). Helm re-evaluates `now` on **every render**, so the annotation moves on every deploy — which is *why* every deploy rolls the controller pod at all. |
| **How the controller reads it** | One Downward API env var, `KUBECODER_DEPLOYMENT_ID ← fieldRef: metadata.annotations['deployment']`, alongside the two the pod already has. Resolved once at startup into `Settings.deployment_id` (`config._resolve_deployment_id`) and never re-read. |
| **The value** | **Opaque** — compared, never parsed (it happens to be a timestamp, embedded space and all), carried verbatim. |
| **The stamp** | `PodComposer` writes it onto **every** env pod as the controller-internal annotation `kubecoder.local/deployment-id` (`constants.DEPLOYMENT_ID_ANNOTATION`) — the pattern the tool-sidecar / shared-repo markers already use. It is **not** a wire contract and **not** a restart-fingerprint member (after a deploy every running pod carries the *previous* id; treating that as a manifest-shaped delta would 409 every safe-sync until the env was rolled). |
| **How the pass reads it back** | Off the **live cache** — `LivePod.deployment_id`, lifted from the annotation by the same `live_pod_from_obj` extraction the watch uses. The pass takes **no** k8s read and parses no annotation of its own. `None` when the pod carries no stamp. |

## The predicate — exactly which envs are rolled

An env is rolled **iff all four** gates hold (`UpgradeRollService._roll_one`):

1. **Its pod is alive** — present, **not terminating**, **not in a failed phase**, via the single
   `live.pod_liveness` predicate ([recovery.md](recovery.md)), read off the warmed cache.
2. **Its recorded op is a bring-up op** (`create` | `start` — `metadata.BRINGUP_OPS`, the same set the
   recovery pass uses).
3. **No async job is in flight for it** (`EnvironmentService.job_in_flight`).
4. **Its pod's stamped id ≠ the controller's own.** A **missing** stamp counts as **stale** — a
   pre-slice pod, or one composed by a controller that had no id — so the first deploy after this
   slice rolls everything once. The log says `unstamped` rather than printing an empty old id.

What falls out of the gates, and why each one is deliberate:

- **An env converging down is never re-driven** (gate 2). `op=stop` (stopping / stopped) and
  `op=delete` (being torn down) are excluded: a roll that "restarted" such an env would fight the very
  teardown it is under. A **stopped** env is excluded twice over (no pod, and `op=stop`).
- **An env mid-bring-up with no pod is not rolled** (gate 1) — its bring-up died with the previous
  controller process. There is nothing stale to roll (no pod), and the next pod created for it carries
  the current id. It belongs to [recovery](recovery.md); this pass records nothing on it.
- **A terminating pod or a failed corpse is not rolled** (gate 1). A terminating pod is already going;
  a corpse runs no worker at all. Recovery / the Retry path replace them, and the replacement is
  composed under the current id.
- **An env in `error` whose pod is still alive IS rolled** (gates 1+2 both hold — `error` is a
  *recorded error* under a bring-up op, not an op of its own). Its status is `error` (a recorded error
  wins over the pod — [status-derivation.md](../state/status-derivation.md)) but a live pod means a
  **live, stale worker**: exactly the skew this mechanism exists to close. Nothing else would ever
  replace that pod, either — a `/start` against a live same-named pod leaves the pod in place
  (`create_pod`'s live-pod no-op, [imperative-client.md](../kubernetes/imperative-client.md)). The
  roll's `stop()` removes it and `start()` clears the recorded error and re-drives; if the bring-up
  fails again the error is simply re-recorded.
- **The gate-3 job check is not decoration — and it is the invariant's one exception.** At boot it is
  normally `None`, but the recovery kick that runs *immediately before* the pass can submit a teardown
  (delete-resume), and a later reordering must not silently start fighting a live job. The gate sits
  *before* the stamp compare and **stays** there: an env with a live job is never rolled, whatever its
  stamp says. But the stamp decides **which** skip it is. A skipped env whose pod is already **current**
  loses nothing and is skipped **quietly**. A skipped env whose pod is **stale** is left running the
  previous deployment's worker when the pass returns — so it is logged at **warning**, per env (its
  stamp, this deployment's id, and that the operator must Stop and then Start it once the job
  finishes), and counted in its own `LEFT STALE` bucket, never folded into the benign skips. *At boot
  today this cannot happen on a stale env at all:* the only job the recovery kick can submit is the
  delete-resume teardown, whose envs are `op=delete` and are excluded by gate 2 already. The warning
  exists for the reordering that would make it reachable.
- **A second boot rolls nothing** (gate 4): after a roll the pods carry the current id. A controller
  **crash-restart, OOM-kill or in-place container restart keeps the same pod**, hence the same id — so
  it too rolls nothing.

## The roll goes through `stop` → `start` — and that is load-bearing

**Restart = `EnvironmentService.stop()` then `EnvironmentService.start()`** — the same pod-recreate the
full-sync restart already drives ([sync.md](sync.md)). **Never a raw pod delete, and never a second
restart primitive.**

That is not a convenience. It is **the pod-delete rule** ([recovery.md](recovery.md), *"The rule a
controller-initiated pod delete must obey"* — D154, which names this mechanism), satisfied by its
option **(a)**: `stop()` records `op=stop` **before** it deletes the pod, and `set_op` is the pod-alive
marker's one clearer — so by the time the pod goes away the env holds **no evidence**, and the
departure detector reads a rolled pod as a **commanded** departure rather than an eviction. Without it,
the roll would flag every healthy env it rolled `error`.

> **Every pod removal this mechanism performs — including the force-Kill escalation below — preserves
> that property, because every one of them goes through `EnvironmentService`, and every op there
> records itself first.** A future change to any pod path must not break this.

The bring-up `start()` submits runs **asynchronously** on the existing executor and rides the old pod's
termination grace exactly as the full-sync restart does (`create_pod`'s being-deleted 409 →
`wait_for_pod_gone` → recreate). The pass itself returns as soon as the ops are issued; it does not
wait for the envs to come back.

## The failure posture: invariant first

The roll is **tear-down-first** — `stop()` has destroyed the pod by the time `start()` runs. A failure
between the two steps must leave the env neither **quietly running a stale worker** nor **quietly
down**:

| Failure | What it would leave behind | What the roll does |
| --- | --- | --- |
| **The graceful delete fails** (a non-404 k8s error on `delete_pod`) | `op=stop` is recorded and the **live pod is still there** → the env wedges in `stopping` with the stale worker running, and the recovery pass deliberately **never re-drives a stuck stop** (only the operator's Kill clears it) | **Escalate to the force-Kill path** — `EnvironmentService.kill()`, D111's zero-grace escape hatch, which exists for exactly this wedge ([operations.md](operations.md)). If the kill clears the pod the roll continues normally (`start()`). If the kill **also** fails, the pod may still be alive and stale → **record the failure** |
| **`start()` is refused or raises** — most plausibly the admission 409, and *the deploy that lowers `maxEnvironments` is exactly the deploy that fires the roll* ([admission.md](admission.md)) | the pod is **gone** and `op=stop` stands → the env derives **`stopped`**: a running env taken down and left down, indistinguishable from an operator `/stop`, with no notification | **Record the failure** — never a silent `stopped` |

**"Record the failure" means: a bring-up op *plus* the error.** This is the one trap in the mechanism.
`derive_status` consults the recorded error **only** under a bring-up op — with `op=stop` it answers
`stopping` / `stopped` *before* the error is ever read ([status-derivation.md](../state/status-derivation.md)),
so an error recorded under `op=stop` is **invisible**. The failed roll therefore writes `op=start` (the
honest marker: the env's desired state *is* running) **and** the error, as one unit under the store's
per-env lock, and reconciles — so the env derives `error` and the reconciler emits the existing loud
`environment.error` ([events.md](../surfaces/events.md)).

**And it does not reach for `start()` to get there.** `start()` clears the error, re-checks admission
and submits a bring-up — which, against a still-alive stale pod, hits `create_pod`'s live-pod no-op and
converges the env back to `running` **with the stale worker**. That is precisely the lie this posture
forbids. The failure is recorded straight on the store (`set_op` + `append_issue` + reconcile — the shape
`EnvironmentService._record_error` already uses).

The recorded message is **honest and actionable**: it names the upgrade roll and the cause, and for the
un-deletable pod it tells the operator that **Kill + Start** is the escape hatch — a bare Retry cannot
replace a live same-named pod. **The cause is a summary, never a dump** (`_cause`): the instruction is
the half the operator must read and it sits *behind* the cause, so a k8s `ApiException` — whose
`__str__` is `(500)` / `Reason:` / `HTTP response headers: …` / `HTTP response body: …` — is reduced to
the two parts that identify it (**status and reason**), everything else is collapsed to one line, and
whatever the type the result is **capped** (`CAUSE_CAP`). No exception can push the instruction out of
view.

Three consequences worth stating:

- **A cap lowered below the running count produces `running − limit` envs in `error`,** chosen by
  iteration order. That is the accepted outcome (down and loud beats stale and silent); the admission
  409 carries `node` / `runningEnvironments` / `maxEnvironments`, so the log says exactly why.
- **The async half needs no new code.** A pod wedged `Terminating` past `wait_for_pod_gone`'s cap makes
  `create_pod` re-raise the 409; `_bring_up` catches it and records an error under `op=start` → `error`
  + `environment.error`. Same end-state, existing path.
- **Recovery and the departure detector stay quiet on all of it.** A recorded error latches the
  detector's error gate, and `recovery._is_stuck` requires that the env hold **no `error`-severity
  entry** (`EnvMetadata.has_error`) — so neither fires a
  second, contradictory error on an env the roll already flagged.

**Per-env containment means *contained **and** recorded*.** One env's failure is logged and the pass
moves on to the next (a pass-level failure must never take the controller's startup down) — but the two
failures that can leave an env half-rolled are always recorded on the env, never merely swallowed. The
pass's catch-all is a **backstop**, not a proof of innocence: most exceptions that reach it were thrown
*before* any mutation (an unreadable record, a vanished folder) and leave the env exactly as it was, but
an env can reach it with its **pod already gone** (the failure-recording reconciles outside its own
guard).

**And the recording can itself fail.** `set_op` + `append_issue` guard `KeyError` (the folder raced away
under a delete — there is nothing to record on); any *other* store-write failure — an IO error on the
share — arrives **after** the roll already took the pod down (or failed to), so the env is left
half-rolled with **nothing recorded**. The store's per-env lock makes the two writes *serialised*, not
**atomic**, so where the failure hits decides what is left:

| Where the write failed | What the env is left holding | Who, if anyone, revisits it |
| --- | --- | --- |
| `set_op` landed, `append_issue` did not — **pod gone** (the refused-`start()` leg) | `op=start`, no *new* error, no pod → **`starting`**, still counting against admission | The **recovery pass**: a pod-less bring-up env past `GRACE` **with no recorded error** gets recovery's own *generic* no-pod error ([recovery.md](recovery.md)) → `error` + the loud event, minutes late and in recovery's words rather than the roll's |
| `set_op` landed, `append_issue` did not — **pod still alive** (the un-deletable-pod leg) | `op=start`, no *new* error, a live pod → **`running`** if it is Ready, **`starting`** if not | **Nothing.** The quiet stale worker the mechanism exists to prevent, reached only by a *triple* fault (graceful delete failed → force-Kill failed → store write failed). The log line is the only thing that says so |
| …but the pod is **terminating** (the delete reached the API server and *then* failed the client) | same record; the pod is on its way out, so the env settles **pod-less** | The **recovery pass** — once the pod finishes going, this env satisfies `_is_stuck` exactly like the pod-gone row, so it **self-heals**. Telling the operator "only you can fix this" here would be as false as promising a rescue that never comes |
| …but the pod is a **failed corpse** | same record; the corpse stays in the cluster → **`error`** (the Failed phase) | **Nothing.** A corpse does not go away on its own, so the cache keeps showing a pod and recovery — which requires *no* pod — never looks at the env |
| `set_op` did not land | `op=stop`, no *new* error → **`stopped`** (pod gone) or **`stopping`** (pod there) | **Nothing** — recovery deliberately never re-drives a stuck stop; only the operator's Kill clears it |
| **any of the above, on an env that arrived already in `error`** (CT-10's live-stale-pod-in-`error` — and what a *previous* roll's un-deletable-pod failure leaves behind) | the **old** error survives all of it: `stop` does not touch the stored issues, `kill` never clears them, `start` raises admission *before* its `clear_issues` → **`error`**. The store **appends**, so this failure joins the older entry rather than replacing it — and `status_reason` then shows this one, the newest (`EnvMetadata.latest_error`) | **Nothing.** `recovery._is_stuck` requires no `error`-severity entry, so a pre-existing error makes the env invisible to the backstop — and the card the operator sees is about the *earlier* incident, not this one |

**The op is written first on purpose:** a landed `op=start` is the one thing that lets the recovery
backstop rescue the common (pod-gone, error-free) leg at all — an env left at `op=stop` is inert and
nothing ever looks at it again. What no ordering can buy is a *recorded* error: a store that cannot be
written can hold no posture at all (`EnvironmentService._record_error` guards exactly the same way), so
the roll invents no retry and no rollback for it. What it does is **refuse to be quiet** — one loud line
naming the env, that the failure is **unrecorded**, the state it is *actually* in, and that Kill + Start
is the recovery once the store is healthy.

**That line does not narrate this table — it reads the record back.** `_unrecorded_state` takes the
env's `metadata.json` *as it stands after the failed write* plus the pod the env is left with, and runs
the same `derive_status(op, pod, errored=meta.has_error)`
([status-derivation.md](../state/status-derivation.md)) every other reader of an env answers from; the
pod is classified through the one `pod_liveness` predicate, so a pod the delete *marked* before the call
failed is reported as **terminating**, not as a worker still serving. Nothing about the state is
inferred from what the roll was trying to do — every version of this line that reconstructed the state
from "the facts that matter" got some cell of it wrong (the op it meant to write, a pod assumed Ready,
an error the env arrived with).

**And the same goes for the other half of the sentence — *who* will revisit this env.** It is answered
against recovery's actual predicate (`_is_stuck`: pod-less **+** bring-up op **+** no recorded error),
and the question is *where the env settles*, not what it holds this instant: a **terminating** pod
settles pod-less, so that env self-heals and the line says so; a **corpse** does not, so it does not.
Both directions of that claim are lies worth avoiding — promising a rescue that never comes (an env
holding an older error), and telling an operator "nothing but you will bring it back" about an env that
recovery flags on its own a few minutes later.

**The invariant the pass leaves behind:** when it returns, **no env is left running a pod stamped with
an older or absent deployment id.** Every such env has either been driven onto a new pod (`stop` →
`start`) or carries a recorded error under a bring-up op — so it derives `error` and the operator was
told. Worst case is an env that is **down and loudly reported**, never one quietly running a stale
worker.

It stands on **two bounded conditions**, and both are loud when they fail:

> **1 — no env had an async job in flight when the pass ran** (gate 3). The roll never fights a live
> job, so such an env is skipped — and if its pod was stale it is *still running the previous
> deployment's worker* when the pass returns. It is **never silent**: a per-env **warning** and its own
> `LEFT STALE` count in the summary say so, and the operator's action (Stop, then Start) is named. **At
> boot today this is unreachable on a stale env** — the only job the pre-roll recovery kick can submit
> is the delete-resume teardown, whose envs are `op=delete` and are already excluded by gate 2 — so the
> invariant holds absolutely as the pass is wired *now*. The condition is stated because gate 3 outlives
> that wiring: the first change that lets a bring-up be in flight for a running env at boot makes it
> reachable, and it must be loud, not silent.
>
> **2 — the metadata store is writable.** The invariant is bought with a *recorded* error, and a store
> that cannot be written records nothing — for this pass or any other (`EnvironmentService` guards the
> same way). The failure table above is the whole truth of it: the worst cell is the *triple* fault
> (graceful delete failed → force-Kill failed → store write failed), which leaves an env reading
> `running` on the previous deployment's worker. There is no posture that repairs a broken store, so
> what the roll owes here is **one loud log line**, and it emits it.

## Where it runs in the lifespan

`app.py`: emitter → `watch.start()` → the one-shot recovery kick + loop → **the roll** → the shared-repo
GC kick + loop → `notifications.start()`. Blocking (k8s + disk), so it runs off the event loop
(`anyio.to_thread.run_sync`) like its neighbours ([wiring.md](../architecture/wiring.md)). Three
orderings, and the first is a correctness requirement:

- **After `watch.start()` — mandatory.** The pass reads pod state from the live cache, which
  `watch.start()` warms synchronously with a full authoritative list. Run it before the warm and every
  env reads pod-less: the pass would silently roll **nothing** — a missed roll, the exact hole this
  mechanism closes.
- **After the recovery kick.** So recovery judges "stuck" against the *pre-roll* world (the roll
  refreshes `op_set_at` via `set_op`) and any teardown it resumes is already in flight and visible to
  gate 3. The two act on **disjoint sets**, so this is legibility, not a race.
- **Before `notifications.start()`.** That call actively dials every already-running env's worker SSE
  ([notifications.md](../surfaces/notifications.md)). Rolling first means the subscriber set converges
  once, on the pods that will still be there. The set self-heals through `on_env_changed`, so this is
  efficiency and log hygiene, not correctness.

## Visibility: logging plus the events the ops already emit

**No new notification surface** — no Telegram push, no new `EventType`, no contract change. The roll
rides the normal `stop` / `start` ops (which already emit their per-env lifecycle events) and the
failure path rides the existing `environment.error`; both go through the reconciler chokepoint.

The log is the whole rest of the surface:

- one line per **rolled** env — the env-id, the **old** id (or `unstamped`) and the **new** one, and
  that the reason is a new deployment;
- one line per **failed** env — what failed (delete → escalated to force-Kill → still failed; or the
  start refused, with the reason) and that an error was recorded;
- a **warning** per env **left stale** — skipped by gate 3 with a stale pod: its stamp, this
  deployment's id, that it is *still running a worker from the previous deployment*, and that Stop +
  Start is the operator's action once the job finishes;
- one **loud** line for the leg that could record **nothing** — the store write failed after the pod
  was taken down: the env is down, unrecorded, and will read as neither `error` nor a notification;
- one **summary** line — the controller's deployment id and how many envs were considered, rolled,
  failed and skipped (by reason class), plus the `LEFT STALE` count **kept out of the skipped total**
  so a stale skip can never be absorbed into `already current`. **A pass that rolls nothing still leaves
  that line**: "the pass rolled nothing" must be distinguishable from "the pass never ran".

## Fail-soft: the missing-id fallback

A subscripted `metadata.annotations['deployment']` fieldRef whose key is missing resolves to `""` and
the pod still starts — so a dropped or renamed chart annotation arrives as a **blank** id, and a blank
id would equal every *other* blank id: roll nothing, forever. So an absent **or blank**
`KUBECODER_DEPLOYMENT_ID` falls back to a **fresh per-process id**, degrading the guarantee to *"roll
every env on every controller start"* — wasteful, but never stale — and says so loudly at startup
(`config._resolve_deployment_id`). The coupling can degrade into **over-rolling; it cannot silently
degrade into a missed roll.**

## Two decisions this rests on

**Why a compare, and not simply "roll on every controller start"** (the simpler trigger the operator
first blessed): both fire on the same event — a controller start — and both restart every env on every
deploy, because the helm-render timestamp always changes. But the compare is **idempotent**: a
controller OOM, an in-place container restart or a crash-loop keeps the **same** pod and therefore the
same id, so it rolls **nothing**. Rolling unconditionally would amplify a crash-looping controller into
repeated mass env restarts, killing in-flight Claude sessions each time.

**Why the deploy stamp and never an image ref.** Digest pinning was abandoned (cancelled slice 056), so
the configured worker image is the static moving tag `registry:5000/kubecoder-worker:latest` and
carries **no** version signal: a mechanism reading it would compare `:latest` to `:latest` and detect
nothing. A controller *digest* would under-roll if a build ever left the image byte-identical — and a
missed roll is the correctness hole, whereas an extra roll is merely wasteful. **Over-roll is safe;
under-roll is a bug.** Keying on the stamp also leaves the future image-pinning work (D145 / Triage
#180) free to choose any propagation mechanism it likes: this mechanism reads nothing about image refs.

## One caveat: a rolling helm upgrade can briefly leave two controllers alive

The chart sets no `strategy: Recreate` on the controller Deployment (D141 is planned, not landed), so a
helm upgrade can run the old controller pod alongside the new one for a moment. The old process only
**observes** the roll — it re-drives nothing (its own boot pass ran long ago, and nothing re-runs it) —
and duplicate lifecycle events are tolerated by contract (D025, at-least-once). So the window is noisy
at worst, never incorrect.

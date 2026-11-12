# Restart: validate, then recreate the pod

`POST /environments/{envId}/restart` applies a **running** env's on-disk `.kubecoder/config.yaml` by
recreating its pod. It is the only way an authored configuration change reaches a running
environment (D206), and it is not a service of its own: it is `EnvironmentService.restart`, the
existing `stop()` → `start()` composite of [operations.md](operations.md) fronted by validation.
Every dependency the validation needs — the storage layout, the manifest reader, the composer, the
metadata store — was already on that class.

The route is **body-less**: there is nothing to choose. It always answers `202` + the
`Environment`, because it always schedules a bring-up and so never has `stop`'s already-at-target
`200` to give. The whole body is blocking (disk, git, k8s), so the route runs it off the event loop.
Absent a wait, the snapshot it answers with still reads `running` — the old pod is only *being*
deleted, and a terminating pod is a present one to `derive_status` — so the transition is reported by
the state frames the pod's own changes publish, never by the answer. A caller that would rather be
answered from the pod this restart brings up passes the optional `wait`/`waitMs` query
([controller-api.md](../../../docs/api/controller-api.md)); this is the route it matters most on,
because the wait's predicate is anchored to the bring-up the call scheduled and so can never be
satisfied by that pre-bring-up snapshot, which reads `running` with `setupRunning` false. The
manifest errors it maps are [manifest-guards.md](manifest-guards.md).

## The step order is the contract

1. **Running, or refuse.** An unknown env is `404`; any other status is `409 conflict`. A stopped
   env is Started, not restarted.
2. **Re-read `.kubecoder/config.yaml` fresh off disk and compose a candidate.** `422
   validation-error` for a configuration the composer refused, carrying its own message as the
   problem `detail`; `422` under a distinct title for a file that is **absent**; `503
   secret-catalog-unavailable` for an unreadable catalog Secret.
3. **Node admission** — `check_admission(env=…)`, the same check `start` runs, hoisted **ahead of**
   the stop. A refusal is `409 admission-blocked` ([admission.md](admission.md)). The check excludes
   the restarting env's own slot, so a node at its cap does not refuse the restarts of the very envs
   filling it, and admits a capacity-exempt env on any count. The check is the ordinary one even for
   an env whose pod carries a timer overflow lease: the restart ignores the lease and the new pod
   carries none
   ([runs.md](../timers/runs.md#a-scheduled-run-may-start-above-the-cap-on-a-lease-d283)), so where
   the others alone fill the node's cap, it is refused here, before its pod is touched.
4. **`stop()` then `start()`.** Never a raw pod delete (D154, [departure.md](departure.md)): `stop`
   records `op=stop` before it removes the pod, so the departure detector reads the removal as
   commanded.

## Every refusal lands before any mutation

Steps 1–3 all run ahead of the `stop`, and that ordering is the point of the verb rather than an
implementation detail. A refused restart leaves the pod, its repo checkouts, its Services and its
issue list exactly as they were, so the dev's recovery loop is *edit → restart → read the
composition error off a still-running pod → fix → restart*. The refusal carries the whole error: the
`422`'s `detail` is the composer's own message, and every client renders `title` + `detail`
([errors.md](../architecture/errors.md)).

Two refusals are worth telling apart in the prose because they are not distinguishable by status
code:

- The **absent-file** `422` refuses rather than falling back to D060's default manifest. That default
  onboards a repo that never had one, and composing a *running* env from it would strip the repos,
  services and tools it is running with ([recovery-mode.md](recovery-mode.md)). Its `detail` is fixed
  prose rather than the exception's text, because `ManifestNotFound` carries the controller's own
  absolute on-disk path — meaningless to a dev reading it from inside their pod.
- The **catalog** `503` is an upstream-dependency failure, not unprocessable input: the catalog
  Secret could not be read at all, and that hits every env's next restart alike
  ([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)). A key the *manifest* names
  and the catalog does not hold is not this: the file is at fault there, so it is one of the `422`s
  ([manifest-guards.md](manifest-guards.md)).

The candidate composed in step 2 is **thrown away** — bring-up composes the pod it actually applies.
So the seam hands the composer throwaway control and self-action tokens rather than reading the
env's real ones, and passes the display name only to keep the candidate honest.

## Step 2 on its own: the manifest check (D302)

`POST /environments/{envId}/manifest-check` runs step 2 on a manifest the caller sends, and nothing
else: no status check, no admission, no stop and no start. Restart and the check share **one** seam,
`EnvironmentService._compose_candidate(env_id, repo, text)` — restart hands it the text it re-reads
off the checkout (`_restart_candidate_text`), the check the request's `manifest` — so a manifest the
check passes is one restart's step 2 passes, and a refusal is the problem document restart would
answer, `422` or `503` alike. Two implementations of the question, one in the controller and one in
`kc`, would drift apart the first time composition grew a rule; one seam cannot. The manifest reader
is split to make that possible: `read_manifest_text` and `parse_manifest`, which `read_manifest`
joins.

The body's `repo` (`owner/Name`, held to create's format and not to the namespace whitelist, since
nothing is cloned) is the primary the candidate is composed as, so a manifest is checked as the
configuration of the repository it belongs to, not necessarily the env's own. The candidate is
otherwise composed as the route's env, under its id and display name; no composition refusal reads
the env id. The env may be in any status, nothing is read off its checkout and nothing is written.
The check needs no running env, but its caller is always one: `kc env check` sends the file with the
env's own self-action token (`check`, [auth.md](../architecture/auth.md)), and places the file in a
repository by its git checkout's `origin` remote. A pass says nothing about admission or the env's
status, which restart checks around step 2.

## The start half never strands the env

Step 4's `start` re-checks admission of its own, and that re-check can refuse **after** the pod is
already gone — the one race the pre-check cannot close. That failure is **recorded**: `op=start`
plus an `error`-severity issue, written together under the store's per-env lock. `op=start` is both
the honest marker and the load-bearing one, because `derive_status` consults a recorded error only
under a bring-up op; an error left under `op=stop` would be invisible and the env would read as a
plain, silent `stopped` — a running env taken down and left down, indistinguishable from an operator
Stop. The recording deliberately does not go through `start()`, which clears the error.

The recorder **never raises**. It runs inside restart's `except` block, so an exception escaping it
would replace the refusal the caller is owed with a generic `500 internal` and take the log line
reporting the wreckage with it. A store that cannot be written cannot be worked around; it is
reported.

The upgrade roll records a start refusal the same way, through the same `errors.cause_text` /
`CAUSE_CAP` pair, so the two paths word their cause identically
([upgrade-roll.md](upgrade-roll.md)).

## What a restart applies, and what it costs

Everything the pod spec and the env's Services are composed from: the profile and its resources,
services, ports, secrets and secret files, the github level, tools, shared repos, `env`, home
overlays, kube access and the image builder — plus everything that rides `env.json` on the env
ConfigMap ([env-configmap.md](../kubernetes/env-configmap.md)). There is no comparison against the
running pod and no question of whether an edit "needs" a restart: applying a config change **is**
recreating the pod.

The convergence work all belongs to bring-up, which is why restart adds none of its own:

- **Missing repos are cloned by bring-up**, through the clone-if-absent rule that never pulls,
  fetches or resets a present checkout (D045/D090, [provisioning.md](provisioning.md)). A checkout
  dropped from the manifest stays on disk.
- **The HTTPS-offload front Services are converged by bring-up**, unconditionally
  ([https-offload.md](../kubernetes/https-offload.md)), so an offload flip is applied by the same
  recreate as everything else.

The price is a full pod recreate every time: tool-container state and running sessions are lost, and
a VS Code tunnel the deployment composed re-registers. A newly declared repo can be `git clone`d by
hand into `/work` in the meantime — the next restart's clone-if-absent no-ops on it — but nothing else reaches a running
pod without one.

## One verb, and no "does this need a restart?" question (D206)

**Applying a configuration change recreates the pod — always.** The controller compares no running
pod against a candidate, classifies no edit as restart-needing or not, offers no mode, and has no
way to apply a change without the recreate. There is one verb, and it always ends in a bring-up.

The alternative — deciding per edit what a change costs — is what this rules out, and the reason is
that the decision is nearly all cost. Almost every authored edit reaches the pod spec, so the
classifier's answer is "restart" almost every time; what it buys is one in-place capability and a
pre-flight answer, against a comparison that has to model the whole composition and be re-taught
every time the composition grows a member. A verb with no question in it cannot get the question
wrong.

So the price above is **accepted, not mitigated**. Softening it — an in-place apply path, or a "you
don't need a restart for this" signal — rebuilds exactly what is deliberately absent.

## Who may call it

`restart` is on the self-action whitelist ([auth.md](../architecture/auth.md), D101/D102), so an
in-pod principal may restart its own env with the per-env self-action token — which is exactly the
dev fixing a broken config from inside the pod that is about to be replaced. The controller answers
before teardown reaps the caller, so an in-pod `kc env restart` gets its answer and then loses its
process.

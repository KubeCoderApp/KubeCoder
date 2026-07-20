# Admission gate

`CapacityService` (`capacity.py`) decides whether a new or resumed env may run. The gate is a
**per-node environment count cap**, not a memory check (D066): env pods are composed with a **0 memory
request** (D124, [pod-composition.md](../kubernetes/pod-composition.md)), so the scheduler does not
bound them by memory and the count cap is the only capacity governor there is. This supersedes the
earlier memory-sum gate (D013/D023).

## The count cap

The cap lives in the controller config as a `nodes` map (`{srvk8s4: {maxEnvironments: N}}`). On
`create`/`start`/`reset` the gate resolves the **target node** — the node whose labels satisfy the
configured env-placement affinity (the zpool + performance labels, read off node metadata) — counts
the admission-counting envs already on it (`provisioning|starting|running`, via
`EnvStatus.counts_against_admission`), and raises `409 admission_blocked` when that count is already at
`maxEnvironments`. The problem carries `node`/`runningEnvironments`/`maxEnvironments` extensions, which
the bot renders as an operator-friendly capacity refusal. A `start` excludes the env's own slot so it
doesn't double-count; a `reset` applies the gate because it ends in a running pod (a stopped env does
not count, so this gates the genuine new slot, not a backdoor). A node with no configured cap admits
with a warning.

## The scheduler must agree: requests are zeroed

The count cap only bounds admission; the **kube-scheduler** independently fits pods by summed
resource **requests**. If composed pods carried memory requests, the scheduler would fill the node on
requests first and reject envs well under the count cap (srvk8s4 hit `FailedScheduling: Insufficient
memory` at 96% requests with only 3 envs, 2026-06-27). Declaring **limits only** is not enough to
avoid that: Kubernetes defaults an omitted request *to the container's limit*, in the API server's
defaulting pass — before admission plugins run, so a namespace `LimitRange` with
`defaultRequest.memory: "0"` never gets to see it. So the **composer** writes `requests.memory: "0"`
onto every composed container that declares a memory limit and no explicit request (D124) — see
[pod-composition.md](../kubernetes/pod-composition.md). With requests at 0, scheduling is bounded only
by the count cap, end-to-end; limits stay to cap usage.

This is a **deliberate overcommit**, taken knowingly. The scheduler no longer protects the node: the
cap admits envs whose *summed limits* exceed what the node could satisfy if every one of them ran flat
out, so a node-level OOM tail exists. Limits still cap each container, and the count cap is what bounds
the node. srvk8s4 is a plain fixed-size 20 GB node — its reported allocatable is entirely reliable; the
count cap is a policy choice, not a workaround for a node that lies about its memory. Measuring real
usage and setting honest per-container requests is deferred work (parked in Triage → Later), not an
oversight.

## /capacity is informational

`GET /capacity` reports the node's allocatable memory, the running total, and the per-env memory
limits — but that figure is **informational only** and gates nothing (the count cap does). It also
**under-reports**: the running total sums each env's `memory_limit`, which is its **dev container's**
limit alone (`config.profile_memory_limit`), so the service/tool/toolchain/samba sidecars the env also
runs are invisible to it. Read the view as operator visibility, not as a budget; honest capacity
accounting rides with the deferred honest-requests work above.

## The other half of admission: the manifest guards

Capacity decides whether an env *may* run. The **manifest** decides whether the controller can build
one at all: `.kubecoder/config.yaml` is authored in the repo, outside the controller, so everything it
names is checked before a pod is composed out of it. Two seams read a manifest, and both must refuse
the same things:

- **create / start / reset** — `environment_service._bring_up` reads the manifest off the clone, then
  composes and applies. A `ManifestInvalid` here is *recorded*, not raised (the bring-up is async and
  has no pod to read a phase from): `_record_error(validation_error, ".kubecoder/config.yaml is
  invalid")` → status `error` → an `environment.error` event.
- **sync** — `sync_service.sync` composes its *candidate* **first**, before it does anything: the
  repo clones, the `full_sync` stop→start, and the front-Service reconcile all come after. So a
  manifest refused at compose leaves the running env untouched. It maps `ManifestInvalid` to
  `422 problem+json` `validation-error`, and `CatalogUnavailable` to `503`
  `secret-catalog-unavailable` (the catalog Secret is an upstream dependency, so its failure is not
  unprocessable *input*). It maps **nothing else**, so anything else the composer raises still
  escapes to Starlette as a plain 500.

Hence the shape every manifest check shares: a **pure, free-standing** validator in `podcomposer.py`
(deliberately not a composer method) raising `ManifestInvalid`, callable from both seams.

| guard | refuses |
| --- | --- |
| `validate_catalog_names` | a `profile`, a `services` entry, or a `secrets` **value** naming an entry absent from `profiles` / `services` / the live catalog Secret's key set — every unknown name **of those three** in one message (the toolchain check below is separate, and raises on the first) |
| `validate_home_overlays` | a `homeOverlays` / selected-toolchain overlay entry whose derived volume name is invalid or collides ([pod-composition.md](../kubernetes/pod-composition.md)) |
| `validate_shared_repos` | a `shared: true` repo whose url won't parse, or whose derived clone folder / mount path collides |
| `_selected_toolchains` | a `tools[].use` naming a toolchain absent from the catalog — this one checks *inside* the catalog lookup, so it is correct wherever the lookup is first reached |

`_reject_reserved_tool_names` and `_reject_colliding_service_ports` reject inside composition on the
same terms.

### A guard sits ahead of the dereference it guards

The rule not to "tidy" away: **a guard runs before anything dereferences the catalog it guards.**
`validate_home_overlays` / `validate_shared_repos` sit at the top of `_pod()` because nothing upstream
of `_pod` touches overlays or shared repos. `validate_catalog_names` **cannot** sit there:
`compose()` resolves the profile on its first line, and the ConfigMap and Service it builds both read
`config.services[…]` — as kwargs that evaluate before the `_pod` kwarg. It therefore sits at the
**head of `compose()`**, the composer's single public entry point and `_pod`'s only caller, so both
seams reach it. Moved down beside the other two it would still look fine on create, while a mistyped
`profile` or service would again raise a bare `KeyError` out of `compose` — an unhandled **500** on
sync, `internal` rather than `validation_error` on create.

On the create path the guards run **after the clone** (the manifest comes from the clone) and
**before** the post-manifest `storage.ensure_env`, so a rejected manifest mkdirs no overlay/service
dir and applies no pod. `compose()` then re-runs them; they are pure, so the second call is free.

**Free, but its *input* is not.** `validate_catalog_names` takes the admissible secret names as a
parameter, and obtaining them is a live read of the catalog Secret (`SecretCatalog.names`) — the one
thing in this block that costs a cluster round trip. Each seam resolves its own, so a create pays the
read twice: once for the explicit call here and once inside `compose()`. That is per bring-up attempt,
not per projection, and the alternative — caching the set — would put a staleness window between an
ESO update and what the controller admits, which is a worse thing to owe. Taking the set as a
parameter is also what keeps the validator pure and callable from both seams; a validator that read
the Secret itself could not be.

Their **order** there is load-bearing too, for a smaller reason: `validate_catalog_names` goes first,
because `validate_home_overlays` resolves the toolchain selectors (via `_selected_toolchains`) and
would otherwise pre-empt it — but only on create, where it is called explicitly, and not on sync,
where the catalog guard is `compose()`'s first statement. Same order at both seams ⇒ the same manifest
reports the same fault whichever seam refuses it.

### Why an unknown `secrets` value has to be refused here

It is the one name whose absence the cluster never reports. The composed env var is a `secretKeyRef`
into the catalog Secret, emitted blind: the pod is applied, and only the **kubelet** discovers the key
is missing (`CreateContainerConfigError`), leaving the pod **Pending**. A Pending pod derives no
`error` (`derive_status` fails only on `phase ∈ FAILED_PHASES = {"Failed"}`), and `store.py` curates
every waiting reason except the image-pull ones into the generic `Starting pod` phrase — so the env
reports "Starting pod" indefinitely, with no error anywhere. Refusing the name is what stops that pod
from being applied.

The guard closes only the **manifest-authored** subset of that hole. The same silent wedge stays
reachable by other routes — an unsatisfiable affinity, a missing ConfigMap behind a volume, an
image-pull failure. The status model's blindness to a wedged Pending pod is a separate, larger bug,
tracked in Triage (#211).

### The controller's own catalog keys are a deployment invariant

The composer's **fixed** catalog keys — `GITHUB_CATALOG_KEY` and the three `KUBECONFIG_*_KEY`s,
collected as `REQUIRED_CATALOG_KEYS` — are **controller-authored**, not manifest-authored. They are
checked while the admissible name set is resolved (`SecretCatalog.names`), and a catalog missing any
of them refuses composition with `CatalogUnavailable`.

The demarcation is **who declares the key**, not how important any individual key is:

- **The controller's own enumerated keys** are the minimal set the deployment requires from ESO. All
  of them are required, with **no per-key special-casing and no gating on whether a given environment
  happens to project one** — three of the four are projected only under some manifest/config
  conditions, and that is deliberately irrelevant. A missing key is a deployment fault, so it is an
  `error` and composition fails.
- **Manifest-declared names** (`profile`, `services`, `secrets` values, `tools[].use`) are the
  operator's, and are checked against the catalog per manifest by the guards above.

The failure this closes: the kubeconfig volumes are **not** `optional`, so a key missing from the real
Secret was already a hard pod failure — but nothing checked it in advance, and the pod sat Pending
forever with no error. Checking at admission turns that into a refusal that says what is wrong.

A catalog that **cannot be read at all** (absent, or any non-404 API error) is the *other* fatal
condition, and it is deliberately **not** collapsed into an empty admissible set: an empty set would
reject every `secrets:` entry in the fleet, turning one ESO hiccup into a fleet-wide admission outage
on every running env's next sync. A Secret that reads fine but carries **no keys** is not "unreadable"
— it is read-OK-with-no-keys, and fails the required-key check above. Neither condition is a fault in
the operator's `.kubecoder/config.yaml`, so neither is titled as though it were.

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

Capacity decides whether an env *may* run. The **manifest** decides what the controller can build:
`.kubecoder/config.yaml` is authored in the repo, outside the controller, so everything it names is
checked before a pod is composed out of it. Some of those checks refuse the manifest; the
catalog-backed names instead *decide around* the problem and record it (next section). Two seams read
a manifest, and both must reach the same verdict on it:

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
| `validate_home_overlays` | a `homeOverlays` / selected-toolchain overlay entry whose derived volume name is invalid or collides ([pod-composition.md](../kubernetes/pod-composition.md)) |
| `validate_shared_repos` | a `shared: true` repo whose url won't parse, or whose derived clone folder / mount path collides |

`_reject_reserved_tool_names` and `_reject_colliding_service_ports` reject inside composition on the
same terms.

### The catalog-backed names degrade, they do not refuse

The four names a manifest declares against a catalog are **not** guarded at all. An unknown one is
resolved away and what that cost is written down — and the environment **starts**:

| manifest name | composition does | records |
| --- | --- | --- |
| unknown `secrets` **value** | omits that env var | a `warning` naming the env var and the catalog key it wanted, and asking whether ESO has synced |
| unknown `profile` | substitutes the configured default | a `warning` naming the requested profile and the substitution |
| unknown `services` entry | drops it — sidecar, Service ports, data volume, instruction blurb and data subfolder alike | a `warning` naming the dropped service |
| unknown `tools[].use` | drops the toolchain — sidecar, share-init, volumes, Service ports, home overlays, activation entry, instruction blurb and annotation member alike | a `warning` naming the dropped selector |

One entry per problem, so four typos yield four entries the operator can fix independently. All are
`warning` and never `error`: `error` means the environment could not start (D165), and none of these
stops it starting. An **absent or empty** `profile` is not a degrade — it is a legitimate request for
the default, and the check is falsy-gated to agree with `ControllerConfig.profile`'s
`name or default_profile`, so an environment that never named a profile is never warned about one.

The reason is the operator's own, and it is diagnosis ergonomics: one of these names is very hard to
correct from *outside* a dead environment, and a running one is what makes the problem fixable at all.

**A dropped toolchain disappears; it does not linger as a fault.** It contributes no reserved
container name, no overlay dirname and no Service port, so it can no longer trigger the reserved-name
collision, the derived-volume-name collision, the DNS-1123 overlay check or the Service-port collision
it used to. Those refusals lose their subject rather than being suppressed — a toolchain the pod never
receives cannot fail the environment on the strength of an artifact it never contributes.

**The entries reach the environment by one route.** `compose()` returns them on `ComposedEnv.issues`
and `_bring_up` appends them to the env's stored startup-issues list. The composer does not file them
itself because it cannot tell a real bring-up from the sync path's *candidate* composition — and a
candidate creates no pod, so an entry filed from there would claim a startup outcome that never
happened, on a list that is cleared at bring-up and never at sync. A sync therefore records nothing
and answers as normal; the operator sees the omission on the env card, from the last bring-up.

They also **survive a successful bring-up**: `_clear_error_on_success` drops `error`-severity entries
only. That scoping is what makes a degrade visible at all — a degrade is by definition recorded by an
attempt that then succeeds, so an unconditional clear there would leave a green environment with no
record of what was silently dropped.

### A decision sits ahead of the dereference it governs

The rule not to "tidy" away: **whatever settles a catalog name runs before anything dereferences that
catalog.** `validate_home_overlays` / `validate_shared_repos` sit at the top of `_pod()` because
nothing upstream of `_pod` touches overlays or shared repos. The catalog-name degrade **cannot** sit
there: `compose()` resolves the profile on the line after it, and the ConfigMap and Service it builds
both read `config.services[…]` — as kwargs that evaluate before the `_pod` kwarg. It therefore runs at
the **head of `compose()`**, the composer's single public entry point and `_pod`'s only caller, so
both seams reach it.

Degrading **sharpens** that hazard rather than retiring it. A "drop the unknown service" filter
applied after those kwargs have already dereferenced the catalog still raises a bare `KeyError` out of
`compose` — an unhandled **500** on sync, `internal` on create. What holds the placement structurally
is that `degrade_catalog_names` returns a *degraded manifest* and `compose` **rebinds its parameter to
it**: every builder below is handed the degraded manifest because there is no other one left in scope,
so no dereference site can be forgotten.

One dereference lives **outside** the composer: `environment_service._service_subfolders`, which
provisions `sidecars/<subfolder>` before `compose` is ever called. It skips an unknown service with a
tolerant `.get` — the same outcome by a different mechanism. Nothing structurally couples the two
halves, so they are pinned to agree by test; diverge, and an env gets either an orphan data directory
or a sidecar with none.

**The toolchain drop sits one layer lower, and for that reason.** It is the one catalog-backed name
whose dereferences are not all reachable from `compose`: `_bring_up` calls `validate_home_overlays`
and `persistent_overlay_dirs` on the raw manifest *before* composing, and the latter feeds
`storage.ensure_env`. A drop carried only by the rebind would mkdir the `home/<dir>` overlay of a
toolchain the pod never gets — the desync `_service_subfolders` has to be tested for, but built in.
So `_catalog_tools` filters the `tools` entries themselves, and every walk over them is derived from
it: the normalizer, the resolved `{use: ToolchainConfig}` map, the sidecar emission, the parity fold,
the `tool-sidecars` annotation and the reserved-name check. That is what makes this drop's two
halves *incapable* of disagreeing rather than pinned to agree.

The hazard it closes is the same `KeyError` in a sharper form. A toolchain contributes ten-plus
artifacts across seven call sites, and four of those index the resolved map from a loop over the
entries; drop a name from the map while the loop still yields it and each is a raw `KeyError`. Two of
the seven are `ComposedEnv` kwargs evaluated before `_pod`'s, so the sync path meets it as an
unhandled 500. Deriving both the loop and the map from one filter is what removes the possibility.

**The recording does not follow the drop down.** `_catalog_tools` is reached ten or more times per
composition — a count that rises with the manifest's sidecar count, and is higher on create than on
sync — so a warning filed there would be filed ten or more times. It is filed instead from
`degrade_catalog_names`, which `compose` calls exactly once: one entry per dropped selector per
attempt, whatever the manifest declares.

On the create path the guards run **after the clone** (the manifest comes from the clone) and
**before** the post-manifest `storage.ensure_env`, so a rejected manifest mkdirs no overlay/service
dir and applies no pod. `compose()` then re-runs them; they are pure, so the second call is free.

**Free, but the catalog resolution is not.** Obtaining the admissible secret names is a live read of
the catalog Secret (`SecretCatalog.names`) — the one thing in this block that costs a cluster round
trip, and the one that raises `CatalogUnavailable` for the two fatal conditions below. `compose()`
resolves it for its own use; the create path pays for one more, up front
(`PodComposer.assert_catalog_usable`), so an unusable catalog fails the attempt *before*
`storage.ensure_env` provisions anything. Only the assertion is exported there, not the name set: a
name absent from a *usable* catalog no longer refuses anything, so the create seam has nothing left to
check names against. Both reads are per bring-up attempt, not per projection. Caching the set would
put a staleness window between an ESO update and what the controller admits, which is a worse thing to
owe; taking the set as a parameter is also what keeps `degrade_catalog_names` pure.

### Why an unknown `secrets` value is omitted rather than tolerated

It is the one name whose absence the cluster never reports, so dropping it has to be *active*. The
composed env var is a `secretKeyRef` into the catalog Secret, emitted blind: the pod is applied, and
only the **kubelet** discovers the key is missing (`CreateContainerConfigError`), leaving the pod
**Pending**. A Pending pod derives no `error` (`derive_status` fails only on
`phase ∈ FAILED_PHASES = {"Failed"}`), and `store.py` curates every waiting reason except the
image-pull ones into the generic `Starting pod` phrase — so the env would report "Starting pod"
indefinitely, with no error anywhere.

Refusing the name used to be what stopped that pod from being applied. **Omitting the env var stops it
just as completely** — the blind `secretKeyRef` is never emitted, so there is nothing for the kubelet
to fail to resolve — and it leaves the operator with a running environment to fix the manifest from.
The wedge analysis is why the omission is not merely a convenience: composing the reference anyway and
warning about it would reproduce exactly the silent Pending pod this section exists to describe.

Only the **manifest-authored** subset of that hole is closed either way. The same silent wedge stays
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
  operator's, and are **best effort**: each degrades with a recorded `warning` and the environment
  still starts (above).

The failure this closes: the kubeconfig volumes are **not** `optional`, so a key missing from the real
Secret was already a hard pod failure — but nothing checked it in advance, and the pod sat Pending
forever with no error. Checking at admission turns that into a refusal that says what is wrong.

A catalog that **cannot be read at all** (absent, or any non-404 API error) is the *other* fatal
condition, and it is deliberately **not** collapsed into an empty admissible set. Now that an unknown
`secrets` value degrades, an empty set would be worse than the outage it once threatened: every
environment in the fleet would come up on its next bring-up with **every** secret silently omitted
and a pile of warnings blaming ESO, from one hiccup in a single read. Failing the composition instead
keeps the blast radius at "nothing starts until the catalog is back", which is the truth. A Secret
that reads fine but carries **no keys** is not "unreadable"
— it is read-OK-with-no-keys, and fails the required-key check above. Neither condition is a fault in
the operator's `.kubecoder/config.yaml`, so neither is titled as though it were.

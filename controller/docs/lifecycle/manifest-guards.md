# Manifest guards at bring-up

What the controller enforces about a repo's `.kubecoder/config.yaml` once it is parsed: the checks
that decide whether the manifest can be *composed into a pod*. The parse-time rule set — shape,
uniqueness, ranges — belongs to the model and is
[manifest-validation.md](../../../packages/kubecoder-contracts/docs/manifest-validation.md). Whether the
environment may run at all is [admission.md](admission.md).

## Two seams read a manifest, and both must reach the same verdict

- **create / start / reset** — `environment_service._bring_up` reads the manifest off the clone, then
  composes and applies. A `ManifestInvalid` here neither raises nor fails the attempt: the env comes
  up on the **default** manifest instead ([below](#a-refused-manifest-degrades-to-the-default-d204)).
- **sync** — `sync_service.sync` composes its *candidate* **first**, ahead of the repo clones, the
  `full_sync` stop→start and the front-Service reconcile, so a manifest refused at compose leaves the
  running env untouched. It maps `ManifestInvalid` **and** `ManifestNotFound` — the file deleted from
  the checkout under a live env — to `422 validation-error`, told apart by `title` rather than by
  slug, and `CatalogUnavailable` to `503 secret-catalog-unavailable`. It maps **nothing else**:
  anything else the composer raises escapes to Starlette as a plain 500. Sync refuses on both
  manifest faults rather than degrading — falling back here would drop a running env's repos,
  services and tools over a typo; only the bring-up degrades.

Hence the shape every guard shares: a **pure, free-standing** validator in `podcomposer.py`
(deliberately not a composer method), raising `ManifestInvalid`, callable from both seams.
`validate_home_overlays` refuses an overlay entry — manifest or selected-toolchain — whose derived
volume name is invalid or collides ([home-and-overlays.md](../kubernetes/home-and-overlays.md));
`validate_shared_repos` refuses a `shared: true` repo whose url won't parse or whose derived clone
folder collides ([shared-repos.md](../state/shared-repos.md)); `validate_primary_repo_path` refuses
any extra repo — shared or not — landing in the primary repo's own checkout directory (below).
`_reject_reserved_tool_names` and `_reject_colliding_service_ports` refuse inside composition on the
same terms: a tool name shadowing a container the composer emits, and a Service port name the API
server would reject as a duplicate.

On the create path the guards run **after the clone** (the manifest comes from the clone) and
**before** `storage.ensure_env`, so a refused declaration mkdirs no overlay or service dir and
reaches no pod. `compose()` re-runs them; they are pure, so the second call is free.

## A refused manifest degrades to the default (D204)

A `.kubecoder/config.yaml` the controller will not start on brings the env up on the **default**
manifest — the same one a repo carrying no manifest at all gets (D060,
[provisioning.md](provisioning.md)) — rather than leaving it in `error` with no pod ever created.
Fixing a manifest takes a running environment to fix it *from*, which a dead env denies. The fault
class is **every** `ManifestInvalid` a bring-up can raise: the read, the three validators above, and
`compose()`'s own refusals.

Two regions catch it, because those sites do not all fire at one point. `_bring_up` wraps the read,
the `ref` redirect and the three validators in one `try`; `_compose_or_default` wraps `compose()`,
which is reachable only with the clones already on disk. The helper is handed the refusal so far, so
a *default* manifest that then fails to compose is a controller-configuration fault and propagates
like any other bring-up exception. `CatalogUnavailable` is the one manifest-adjacent fault that
still fails the attempt outright — an unreadable catalog leaves nothing to compose with, default
manifest or not.

**No guard is defeated by degrading.** The default manifest declares no overlays, no shared repos,
no extra repos, no services, no tools and no ports, so a refused declaration is *ignored*, never
admitted: nothing refused is provisioned, cloned, overmounted or composed.

**The operator's file is not rewritten.** `ensure_manifest` writes the default back to disk only
when the file is **absent**; a present-but-invalid one is left exactly as authored, because it is
the file they are about to fix.

**`EnvMetadata.manifest_refusal` is what carries it** ([metadata-record.md](../state/metadata-record.md)):
the refusal message itself, so presence is the marker. It has to hold the message rather than let a
reader re-derive one — a manifest refused by a validator or by `compose` parses perfectly on the
next read. It is stamped only once the pod exists, so it never describes a composition that was not
applied, and `set_op` clears it beside the other markers: every re-bring-up passes through `set_op`
or writes a fresh record, so the next attempt re-stamps it only if the manifest is still refused.

The projection reads that marker for everything it has to say about such an env, the file being no
evidence about the pod. It projects the degraded shape (no services, no ports, no `ref`), which
`_load_manifest` answers **without opening the file**; it carries an `error` naming the refusal in
place of the broken-manifest warning ([issues-channel.md](../state/issues-channel.md)); it reports no
shadowed dead weight, and the cleanup endpoint removes none
([shared-repos.md](../state/shared-repos.md)); and it takes `capabilities.github` from the **default
manifest** rather than the `none` a manifest-less env otherwise projects, that manifest being the one
its pod was composed from. The grant is read through the same `build_default_manifest` the bring-up
composes with, at the deployment default **in force now** — so a `defaultManifest.github` an operator
changes under an already-running degraded env moves the card before it moves the pod, like every
other read-model gap ([reconcile-from-cluster.md](../state/reconcile-from-cluster.md)).

Applying the corrected file takes a **new pod** — a full sync, or a Start after a Stop: the running
one was composed on defaults, and no other sync mode re-composes ([sync.md](sync.md)).

## An extra repo may not land on the primary checkout (D197)

`/work/<primary>` is where the environment's own repo — the one its create reference names — is
cloned, and therefore where the `.kubecoder/config.yaml` that defines it lives. An extra repo
declaring that same directory is refused, whatever its `shared` flag, because neither spelling of the
collision is realizable: a `shared` extra hostPath-overmounts the primary's checkout with the other
repo's clone, and an ordinary extra never clones at all, clone-if-absent finding the primary's `.git`
already in place.

The contract's own `repos[].path` dedup cannot make this call — it compares the extras against each
other and never sees the env's create reference, which is not part of the manifest. So the guard is
controller-side, and it is the one that cannot live in `_pod()` with the other two: only `compose()`
is handed the `repo`. It runs at the head of `compose()`, right after the catalog-name rebind and
ahead of every builder, because two builders below would otherwise realize the collision — the
`repoDirs` the env ConfigMap carries, and the shared-repo overmount itself. The create path calls it
once more before provisioning, like its neighbours.

Comparison is on the **effective** path, so a derived path counts exactly like an authored one, and
on the *directory* rather than the string: `manifest_reader.is_primary_checkout_dir` compares as a
posix path, so a legal trailing slash cannot spell its way past. It stays case-sensitive, like the
filesystem it decides about, and a nested `Repo/vendor` is a different directory and still allowed.

That guard alone does not close the second half of the collision, which is a *deletion*: the
dead-weight detector reads its manifest straight off disk, past no admission seam, so it carries its
own skip of the primary's directory against the same predicate
([shared-repos.md](../state/shared-repos.md)).

## The catalog-backed names degrade, they do not refuse

The four names a manifest declares against a catalog are not guarded at all. An unknown one is
resolved away, what that cost is written down, and the environment **starts**:

| manifest name | composition does | records |
| --- | --- | --- |
| unknown `secrets` **value** | omits that env var | a warning naming the env var and the catalog key it wanted, and asking whether ESO has synced |
| unknown `profile` | substitutes the configured default | a warning naming the requested profile and the substitution |
| unknown `services` entry | drops it — sidecar, Service ports, data volume, instruction blurb and data subfolder alike | a warning naming the dropped service |
| unknown `tools[].use` | drops the toolchain — sidecar, share-init, volumes, Service ports, home overlays, activation entry, instruction blurb and annotation member alike | a warning naming the dropped selector |

One entry per problem, so four typos yield four independently fixable entries. All are `warning`,
never `error`: `error` means the environment could not start (D165,
[issues-channel.md](../state/issues-channel.md)) and none of these stops it starting. The reason for
the posture is diagnosis ergonomics — one of these names is very hard to correct from *outside* a
dead environment, and a running one is what makes the problem fixable at all. An **absent or empty**
`profile` is not a degrade but a legitimate request for the default, so the check is falsy-gated to
agree with `ControllerConfig.profile`'s `name or default_profile`.

**A dropped toolchain disappears; it does not linger as a fault.** It contributes no reserved
container name, no overlay dirname and no Service port, so it cannot trip the reserved-name
collision, the derived-volume-name collision, the DNS-1123 overlay check or the Service-port
collision. Those refusals lose their subject rather than being suppressed.

**The entries reach the environment by one route.** `compose()` returns them on `ComposedEnv.issues`
and `_bring_up` appends them to the env's stored issue list. The composer does not file them itself
because it cannot tell a real bring-up from sync's *candidate* composition, and a candidate creates
no pod — an entry filed from there would claim a startup outcome that never happened. A sync
therefore records nothing; the operator sees the omission on the env card, from the last bring-up.
The entries also survive a successful bring-up, because `_clear_error_on_success` drops
`error`-severity entries only — that scoping is what makes a degrade visible at all, a degrade being
by definition recorded by an attempt that then succeeds.

## A catalog service is dropped for a second reason, which is not the manifest's fault

The table above is about names a *repo* declares. A `services` entry the catalog **does** define is
dropped on the same terms when the catalog **entry itself** declares a `secrets` key
([catalogs.md](../config/catalogs.md), D196) that the live catalog does not hold: no sidecar, no
data directory, no exposed ports, no instruction blurb, a `warning`, and the environment starts.

Only the blame differs, and with it the remedy the warning names. An unknown name points the
operator at `.kubecoder/config.yaml`; this one points at ESO and the catalog Secret, because the
manifest is correct and the deployment's catalog is what is short a key. Dropping the whole service
rather than just the env var is the deliberate half: a sidecar started without one of its declared
secrets is healthy-looking and broken on every request.

`podcomposer.unresolvable_service_secrets(service, catalog_names)` is the predicate, and both sites
that decide the drop call it rather than re-deriving it — `degrade_catalog_names`, and
`environment_service._service_subfolders` below.

## A decision sits ahead of the dereference it governs

The rule not to "tidy" away: **whatever settles a catalog name runs before anything dereferences that
catalog.** `validate_home_overlays` and `validate_shared_repos` sit at the top of `_pod()` because
nothing upstream of `_pod` touches overlays or shared repos. The catalog-name degrade cannot sit
there — `compose()` resolves the profile on the line after it, and the ConfigMap and Service builders
read `config.services[…]` as kwargs that evaluate before `_pod`'s — so it runs at the **head of
`compose()`**, the only placement early enough that both seams reach.

Degrading sharpens that hazard rather than removing it: a "drop the unknown service" filter applied
after those kwargs have dereferenced the catalog still raises a bare `KeyError` out of `compose` — an
unhandled 500 on sync, `internal` on create. What holds the placement structurally is that
`degrade_catalog_names` returns a *degraded manifest* and `compose` **rebinds its parameter to it**:
every builder below is handed the degraded manifest because there is no other one in scope, so no
dereference site can be forgotten.

Two dereferences sit outside that rebind. `environment_service._service_subfolders` provisions
`sidecars/<subfolder>` before `compose` is called, and has to skip exactly what the composer drops:
an unknown service, by a tolerant `.get`, and a service whose declared catalog key is missing, by
the shared `unresolvable_service_secrets`. Sharing that predicate is what keeps the second rule from
diverging; the first is still the same outcome by a different mechanism, pinned to agree by test —
as is this walk's own re-implementation of the `ServiceSelector` unwrap. Diverge, and the env gets
either an orphan `sidecars/<subfolder>` for a sidecar that was never composed, or a composed sidecar
whose data directory the kubelet then creates root-owned, since the hostPath mount is
`DirectoryOrCreate` and no later bring-up repairs it. The **toolchain drop sits one layer lower** for the
sharper version of the same reason: `_bring_up` calls `validate_home_overlays` and
`persistent_overlay_dirs` on the raw manifest *before* composing, and the latter feeds
`storage.ensure_env`, so a drop carried only by the rebind would mkdir the `home/<dir>` overlay of a
toolchain the pod never gets. `_catalog_tools` therefore filters the `tools` entries themselves and
every walk over them is derived from it — the normalizer, the resolved toolchain map, the sidecar
emission, the parity fold, the annotation, the reserved-name check — which makes that drop's halves
*incapable* of disagreeing. The recording does not follow it down: `_catalog_tools` runs ten or more
times per composition, so the warning is filed once, from `degrade_catalog_names`.

## An unknown `secrets` value is omitted rather than tolerated

It is the one name whose absence the cluster never reports in advance, so dropping it has to be
*active*. The composed env var is a `secretKeyRef` into the catalog Secret, emitted blind: the pod is
applied, and only the **kubelet** discovers the key is missing. The pod then wedges `Pending` on
`CreateContainerConfigError` and the environment derives `error`
([status-derivation.md](../state/status-derivation.md) owns the wedge rule) — an environment that
cannot start, which is exactly what the degrade posture exists to avoid. Omitting the env var stops
that pod from ever being applied, because the blind reference is never emitted, and leaves the
operator a running environment to fix the manifest from.

## The controller's own catalog keys are a deployment invariant

The composer's **fixed** catalog keys — the github key and the three `KUBECONFIG_*_KEY`s, collected
as `REQUIRED_CATALOG_KEYS` and derived from the composition constants rather than re-listed — are
controller-authored, not manifest-authored. They are checked while the admissible name set is
resolved (`SecretCatalog.names`), and a catalog missing any of them fails composition with
`CatalogUnavailable`.

The demarcation is **who declares the key**, not how important any individual key is. All four are
required — no per-key special-casing, no gating on whether a given environment happens to project
one, even though three of them are projected only under some manifest/config conditions. A missing
key is a deployment fault: the kubeconfig volumes are not `optional`, so it is a hard pod failure
regardless, and checking at composition turns it into a refusal that says what is wrong.

A catalog that **cannot be read at all** — absent, or any non-404 API error — is the other fatal
condition, and it is deliberately not collapsed into an empty admissible set. Since an unknown
`secrets` value degrades, an empty set would bring every environment in the fleet up on its next
bring-up with *every* secret silently omitted and a pile of warnings blaming ESO, from one hiccup in
a single read; failing composition keeps the blast radius at "nothing starts until the catalog is
back", which is the truth. A Secret that reads fine but carries no keys is not unreadable — it is
read-OK-with-no-keys, and fails the required-key check above. Neither condition is a fault in the
operator's `.kubecoder/config.yaml`, so both carry one shared title naming the *catalog*, taken from
a single constant so the recorded error and the sync `503` cannot drift into separate wordings.

**Resolving the admissible names costs a cluster round trip** — a live read of the Secret's key set,
never its values — and a bring-up attempt or a sync makes exactly **one**.
`PodComposer.catalog_names()` is that read, called at the seam rather than inside composition: the
create path calls it before `storage.ensure_env`, so an unusable catalog fails the attempt before
anything is provisioned, and both seams hand the resolved set to `compose()`, which never reads the
catalog itself.

**One read rather than two is a correctness property, not a saving.** The create path's two
consumers of the set straddle the slow clone/chown region — `_service_subfolders` provisions the
data directories at the top, `degrade_catalog_names` drops the services at the bottom — and ESO
rewrites the Secret asynchronously. Two reads could answer differently across that gap, and the
disagreement is precisely the orphan-directory split above.

The read is per attempt, not per projection: caching the set would put a staleness window between an
ESO update and what the controller admits, and passing it as a parameter is what keeps
`degrade_catalog_names` pure.

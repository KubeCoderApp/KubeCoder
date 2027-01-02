# Manifest guards at bring-up

What the controller enforces about a repo's `.kubecoder/config.yaml` once it is parsed: the checks
that decide whether the manifest can be *composed into a pod*. The parse-time rule set — shape,
uniqueness, ranges — belongs to the model and is
[manifest-validation.md](../../../packages/kubecoder-contracts/docs/manifest-validation.md). Whether the
environment may run at all is [admission.md](admission.md).

## Two seams read a manifest, and both must reach the same verdict

- **create / start / reset** — `environment_service._bring_up` reads the manifest off the clone, then
  composes and applies. A `ManifestInvalid` here neither raises nor fails the attempt: the env comes
  up in **recovery mode** instead ([below](#a-refused-configuration-enters-recovery-mode-d205)).
- **restart** — `environment_service._compose_candidate` composes a *candidate* **first**, ahead of
  the stop→start it fronts, so a manifest refused at compose leaves the running env untouched
  ([restart.md](restart.md)). It maps `ManifestInvalid` **and** `ManifestNotFound` — the file deleted
  from the checkout under a live env — to `422 validation-error`, told apart by `title` rather than
  by slug, and `CatalogUnavailable` to `503 secret-catalog-unavailable`. The seam takes the
  manifest's **text**, so the manifest check hands it a sent one through the same path and gets the
  same verdict ([restart.md](restart.md#step-2-on-its-own-the-manifest-check-d302)); the absent-file
  arm is restart's own read, ahead of the seam. It maps **nothing else**:
  anything else the composer raises is a generic `500 internal` like any unmapped failure
  ([errors.md](../architecture/errors.md)). Restart **refuses** on both
  manifest faults rather than falling back — swapping a running env onto the floor would drop its
  repos, services and tools over a typo; only a bring-up enters recovery mode.

Hence the shape every guard shares: a **pure, free-standing** validator in `podcomposer.py`
(deliberately not a composer method), raising `ManifestInvalid`, callable from both seams.
`validate_catalog_names` refuses a name the deployment does not offer (below);
`validate_home_overlays` refuses an overlay entry — the profile's, the manifest's or a selected
toolchain's — whose derived volume name is invalid or collides
([home-and-overlays.md](../kubernetes/home-and-overlays.md));
`validate_shared_repos` refuses a `shared: true` repo whose url won't parse or whose derived clone
folder collides ([shared-repos.md](../state/shared-repos.md)); `validate_primary_repo_path` refuses
any extra repo — shared or not — landing in the primary repo's own checkout directory (below);
`validate_https_ports` refuses more `sslOffload` ports than the worker has numbers to end their HTTPS
on, 40, where the deployment has no HTTPS proxy
([https-offload.md](../kubernetes/https-offload.md#the-workers-numbers)).
`_reject_reserved_tool_names` and `_reject_colliding_service_ports` refuse inside composition on the
same terms: a tool name shadowing a container the composer emits, and a Service port name the API
server would reject as a duplicate.

On the create path the guards run **after the clone** (the manifest comes from the clone) and
**before** `storage.ensure_env`, so a refused declaration mkdirs no overlay or service dir and
reaches no pod. `compose()` re-runs them; they are pure, so the second call is free.

## A refused configuration enters recovery mode (D205)

A `.kubecoder/config.yaml` the controller will not start on brings the env up on the **constant
recovery floor** rather than leaving it in `error` with no pod ever created. Fixing a manifest takes
a running environment to fix it *from*, which a dead env denies. What that floor is, and what the
mode then means to every reader downstream, is [recovery-mode.md](recovery-mode.md); what belongs
here is which faults reach it, and from where.

The fault class is **every** `ManifestInvalid` a bring-up can raise — the read, the five validators
above, and `compose()`'s own refusals — **plus `CatalogUnavailable`**, which shares the outcome
without sharing the blame: a catalog nobody can read leaves nothing to compose with, and the floor
needs none of it.

Two regions catch it, because those sites do not all fire at one point. One `try` wraps the catalog
resolution, the manifest read, the `ref` redirect and the five validators, rebinding the manifest to
the floor and the catalog-name set to empty; `compose()` is caught separately, being reachable only
with the clones already on disk. Both land on the same composition, so there is no third outcome for
a refused file to fall to.

**No guard is defeated by entering recovery.** The floor declares no overlays, no shared repos, no
extra repos, no services, no tools and no ports, so a refused declaration is *ignored*, never
admitted: nothing refused is provisioned, cloned, overmounted or composed. What a refusal raised by
`compose()` cannot un-do is what the provisioning region already wrote to disk under the manifest it
was still trying, D090 forbidding the removal — so the guarantee is about what the **pod** holds,
not what the folder holds.

**The operator's file is not rewritten.** `ensure_manifest` writes the default back to disk only
when the file is **absent**; a present-but-invalid one is left exactly as authored, because it is
the file they are about to fix.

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
is handed the `repo`. It runs at the head of `compose()`, right after the catalog-name check and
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

## Every catalog-backed name resolves, or the transition refuses (D208)

`validate_catalog_names` is the single validator over the names a configuration draws from what the
deployment declares — its two config catalogs, the live secret catalog and its kubeconfig grant
names alike — and a name that does not resolve **refuses the transition** rather than being composed
around. Eight names, seven of them the repo's own:

| name | resolved against |
| --- | --- |
| `profile` | `config.profiles` |
| each `services` entry | `config.services` |
| each `tools[].use` | `config.toolchains` |
| each `secrets` **value** | the live catalog key set |
| each `secretFiles` key | the live catalog key set |
| the catalog key `capabilities.github`'s level needs | the live catalog key set |
| every `capabilities` key but the built-ins `github`, `fleetAdmin` and `capacityExempt` | the grant names `config.kubeconfigs` declares |
| each catalog key a **selected service's own** entry declares (D196) | the live catalog key set |

The last row is the one the operator's file does not spell out: selecting the service is what makes
that entry's `secrets:` keys the environment's problem. It refuses on the same terms as the rest,
because a sidecar started minus one of its declared secrets is healthy-looking and broken on every
request. An **absent or empty** `profile` is not a fault but a legitimate request for the default, so
that check alone is falsy-gated, agreeing with `ControllerConfig.profile`'s `name or default_profile`.

**The github token is required of the env that asks for it**, never of the deployment: a level
naming a catalog key the catalog does not hold refuses *that* environment, by the same per-name rule
as its `secrets` ([secrets.md](../../../docs/conventions/secrets.md), D176). A `github: none` level
names no key and reaches nothing.

**A `capabilities` grant name is the deployment's**, declared by a `controllerConfig.kubeconfigs`
entry and never one of `ManifestCapabilities`' own fields — `github`, `fleetAdmin` and
`capacityExempt`, KubeCoder's built-ins — which the config load refuses as a grant name
([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)). That set lives where the
contracts package cannot see it, so `capabilities` is the one manifest model left open and a typo'd
grant name is caught here rather than at parse — refused with the names this deployment does declare
listed, or `none` where it declares no grant at all. Silently ignoring an unknown key is what that
buys out: the env would come up without the access its file asks for and say nothing about why.

**One refusal names every miss.** The misses accumulate into one joined `ManifestInvalid`, so a file
with three dangling names is fixed in one edit rather than one restart per name. That message is read
twice — as restart's `422` `detail` while the pod is still running, and as the recovery mode's stored
refusal — so it states the bare fact per name and leaves the remedy to whichever seam wraps it.

**Neither wrapping seam asserts whose fault it is**, because neither can: one joined message may
carry the last row's catalog miss beside four faults in the operator's own file. Restart's `422` is
titled *the environment's configuration was refused*, and the recovery entry's remedy names the
file **and** the catalog. The precision that costs the four operator-fault cases is accepted —
the joined `detail` is what names the offending key either way. The sibling `422` for a
`.kubecoder/config.yaml` **absent** from the checkout does still name the file in its title: an
absent file is a fact about that file, not an attribution.

Nothing is substituted, nothing is dropped, and no issue entry is filed for an unresolved name: an
env in `normal` mode is composed from exactly its configuration, with no partially-populated middle
state between the environment the operator declared and the floor. The composer has nothing to say
about a name it could not resolve because it no longer resolves around one.

**The add race is not carved out**, and that is this posture's one real cost. Where a secret operator
writes the catalog Secret on a refresh interval
([secrets.md](../../../docs/conventions/secrets.md)), a configuration naming a key seeded moments ago
refuses until that refresh lands, which is up to the whole interval away. The controller reads no
status of such an operator and so cannot tell *not synced yet* from *removed*; buying that distinction
would cost RBAC on that operator's objects and still not separate removed-from-never-existed. With
External Secrets the window is bounded: a failed reconcile never deletes or blanks already-synced
data, so a key a working env references cannot vanish through lag or outage — only a deliberate removal
takes it away, which is a refusal the operator meant to cause.

## A decision sits ahead of the dereference it governs

The rule not to "tidy" away: **whatever settles a catalog name runs before anything dereferences that
catalog.** `validate_home_overlays` and `validate_shared_repos` sit at the top of `_pod()` because
nothing upstream of `_pod` touches overlays or shared repos. The catalog-name check cannot sit
there — `compose()` resolves the profile on the line after it, and the ConfigMap and Service builders
read `config.services[…]` as kwargs that evaluate before `_pod`'s — so it runs at the **head of
`compose()`**, which is both early enough and the only seam restart's candidate reaches.

Refusing sharpens that hazard rather than removing it: a check made *after* those kwargs have
dereferenced the catalog is a bare `KeyError` out of `compose` — the generic `500 internal` on
restart, `internal` on create, neither of them naming the name that was missing. What holds the
placement structurally is that every surviving dereference sits below it. `config.services[…]`,
`config.toolchains[…]` and `ControllerConfig.profile` all index a name
the validator has just proven present, so none of them carries a tolerant `.get` to be traded away
later; the one name whose absence the cluster would never report in advance — a `secrets` value,
composed as a blind `secretKeyRef` the **kubelet** alone discovers is missing — is refused here rather
than reaching a pod that wedges `Pending` on `CreateContainerConfigError`
([status-derivation.md](../state/status-derivation.md) owns the wedge rule).

**`compose()` alone would be too late for the create path**, which is why the validator has a second
call site rather than one. `_bring_up` reaches `compose()` only after `storage.ensure_env` has
mkdir'd a `sidecars/<service>` dir per selected service and the extra repos have been cloned, so a
refusal landing only there would provision storage for an env that then goes to the floor. It is
therefore also the **first** of the five pre-provision validators — ahead of `validate_home_overlays`,
so a manifest carrying both faults refuses on the catalog name — and being pure, the create path's
second call costs nothing.

That placement is also what keeps a refused cold attempt from mkdir'ing any service directory at
all, not even for a resolvable sibling: the refusal composes the floor, which declares no services,
and the provisioning walk reads that manifest. The walk itself,
`environment_service._service_subfolders`, dereferences the catalog nowhere — it unwraps the
manifest's own `ServiceSelector` entries and hands `ensure_env` the effective service names, which
are the directory names the composer hostPath-mounts. Nothing structural ties the two derivations
together; a test on each side pins them. Diverge, and the env gets either an orphan
`sidecars/<service>` dir for a sidecar that was never composed, or a composed sidecar whose data
directory the kubelet then creates root-owned, since the hostPath mount is `DirectoryOrCreate` and
no later bring-up repairs it.

## The keys the deployment declares for itself are required of the whole deployment

The catalog keys the deployment names itself — each `controllerConfig.kubeconfigs` entry's, and
every value of the deployment-wide `controllerConfig.secrets` map (D275) — collected by
`required_catalog_keys`, derived from those two rather than re-listed, are deployment-authored, not
manifest-authored. They are checked while the admissible name set is resolved
(`SecretCatalog.names`), and a catalog missing any of them fails composition with
`CatalogUnavailable`.

The demarcation is **who declares the key**, not how important any individual key is. Every declared
key is required — no per-key special-casing, no gating on whether a given environment happens to be
granted the file a key holds, or declares a deployment-wide variable itself and so receives its own
entry instead. A missing key is a deployment fault: neither the kubeconfig volumes nor the
`secretKeyRef`s are `optional`, so it is a hard pod failure regardless, and checking at composition
turns it into a refusal that says what is wrong. A deployment that declares neither requires no key
here, and this check passes on any catalog it can read.

A catalog that **cannot be read at all** — absent, or any non-404 API error — raises the same
refusal, and it is deliberately not collapsed into an empty admissible set. An empty set is
indistinguishable from a catalog holding nothing, so one hiccup in a single read would refuse every
environment naming any secret as unprocessable input — a `422` over a file that is correct.
`CatalogUnavailable` keeps the blame where it belongs, and the blast radius honest: no environment
comes up as itself until the catalog is back. A Secret that reads fine but carries no keys is not
unreadable — it is read-OK-with-no-keys, and fails the required-key check above.

Neither condition is a fault in the operator's `.kubecoder/config.yaml`, and the two seams say so
differently because they can afford to. Restart answers a `503` under a title naming the *catalog*,
kept in one constant. A bring-up has an environment to deliver, so it takes the refusal into
[recovery mode](recovery-mode.md) instead, where the message rides the mode's own error entry — the
`503`'s title has no second user, and the operator reads the catalog's name in the refusal text
either way.

**Resolving the admissible names costs a cluster round trip** — a live read of the Secret's key set,
never its values — and a bring-up attempt or a restart's validation makes exactly **one**.
`PodComposer.catalog_names()` is that read, called at the seam rather than inside composition: the
create path calls it ahead of `storage.ensure_env`, so the set is settled before anything is
provisioned from it, and both seams hand the resolved set to `compose()`, which never reads the
catalog itself.

**One read rather than two is a correctness property, not a saving.** The create path's two consumers
of the set straddle the slow clone/chown region — the pre-provision `validate_catalog_names` at the
top, `compose()`'s re-run of it at the bottom — and the Secret may be rewritten at any moment. Two reads
could answer differently across that gap, and then the first call admits a manifest the second
refuses, after `storage.ensure_env` has already provisioned for it: precisely the orphan-directory
split above.

The read is per attempt, not per projection: caching the set would put a staleness window between an
update of the Secret and what the controller admits, and passing it as a parameter is what keeps the validator
pure.

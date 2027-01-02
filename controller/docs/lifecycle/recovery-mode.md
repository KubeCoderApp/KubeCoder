# Recovery mode (D205)

Every environment is in one of two modes and no third: **`normal`** — its pod composed from its own
`.kubecoder/config.yaml` — or **`recovery`**, its pod a *constant floor* composed from nothing that
file or the secret catalog says. Recovery is what a configuration fault costs: an environment that
is still up, still reachable and still holding its checkout, instead of a dead one or one silently
pretending to be normal. What the controller refuses in the first place is
[manifest-guards.md](manifest-guards.md); this doc is what a refusal then costs, and what every
reader downstream is allowed to conclude from it.

## Config- and catalog-independence is the load-bearing property

The floor is `podcomposer.recovery_manifest(repo)`: a `Manifest` naming the repo's own checkout
directory as `cwd`, `github: none`, and nothing else — no profile (so the deployment's
`defaultProfile` resolves, and its `homeOverlays` with it, which config load has already held to
every rule a profile's list alone can break), no services, no tools, no ports, no home overlays of
its own, no extra or shared repos, no secrets or secret files, and no kubeconfig grant, which it
could not name in any case: grant names are the deployment's
([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)).
`PodComposer.compose_recovery` composes it against an **empty** catalog-name set.

That constant-ness is the property, not an implementation detail. The floor is the net a broken
configuration falls into, so anything it read from that configuration could break it in exactly the
case it exists for — and "could recovery also mount X" is a decision to re-take, never a gap to
fill. The empty catalog set is the sharpest instance: the per-file kubeconfig volumes are plain
non-`optional` Secret volumes selecting keys out of the catalog Secret
([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)), and an unreadable catalog is
itself one of the faults that routes an env here, so a floor that projected them would be created
and then held in `ContainerCreating` forever by the kubelet's failed mount. `_kubeconfig_projections`
therefore takes the composition's catalog-name set and emits only keys that set offers, so the empty
set projects nothing whatever the deployment's grant defaults say. What the worker is told is mapped
from those same projections, so the floor cannot describe a kubeconfig its pod lacks — not because
the two agree, but because there is only one list. The deployment-wide catalog secrets take the same
gate (`_deployment_secrets`, D275): a non-`optional` `secretKeyRef` to a key the catalog lacks holds
the dev container in `CreateContainerConfigError`, so the floor carries none of them. The
deployment-wide plain values reference no key and take no gate (D280): the floor carries them, as it
does the default profile's `env`.

The floor is deliberately **not** `build_default_manifest`. That is D060's absent-file onboarding
manifest ([provisioning.md](provisioning.md)): it is per-deployment configuration, and its
`defaultManifest.github` hands out a token the operator never composed for.

What still rides is the environment's own **identity**, which is not configuration input: its repo —
hence the `cwd`, so a dev lands in the checkout they are here to fix — its display name, its tokens,
its dataset and the worker daemon, all of which the composer applies to every pod regardless of
manifest content. The attach transports ride on the same footing for a different reason: the sshd
listener and the code tunnel are composed from `controllerConfig`
([config-model.md](../config/config-model.md)), never from the file, so a recovery env has exactly
the ones a normal env has. The primary clone runs *before* anything can refuse, so the checkout is
on disk under every route into recovery, the create path included.

## The mode is declared state with one writer

`EnvMetadata.mode` and its sibling `recoveryRefusal` are the durable record
([metadata-record.md](../state/metadata-record.md)), and `MetadataStore.set_mode` is their only
writer. `_bring_up` calls it from that attempt's own outcome, once the pod it describes exists:
composed from the env's own manifest → `normal` with no refusal; refused → `recovery` carrying the
refusal message. A successful attempt takes an env back out of recovery by the same call that put it
in.

Nothing else writes it — `set_op` deliberately does not, unlike the two markers it clears — so the
mode survives a Stop and every op transition, and is left only by a bring-up that composes the env's
own manifest successfully. Entry is automatic on every bring-up path, because there is only one:
create, start and reset's re-bring-up all reach `_bring_up`, and everything that recreates an env's
pod — [restart](restart.md), the upgrade roll — reaches it through `start`. There is no `--force`
and no deliberate "enter recovery" verb.

Declared state rather than "recovery iff a refusal string is set" is what makes every reader below a
lookup instead of an inference, and it is why a *stopped* recovery env still reads as one.

Both halves are written on every call, so a record carrying one without the other is corrupt rather
than a state the controller can render — and `EnvMetadata` validates exactly that, a `recovery`
record with no refusal (or a `normal` one carrying one) failing validation and taking the
[poison-record repair](../state/metadata-repair.md) like any other malformed record. That is what
lets the projection read the refusal off a `recovery` record unguarded, instead of putting a literal
`None` in front of the operator as the reason their environment was refused.

## The projection reports the mode; it never derives one

Everything the projection says about a recovery env comes off `meta.mode`, and the file on disk is
not read at all:

- **`_load_manifest` answers "absent" without opening the file.** Its declarations were never
  applied, so projecting them would describe a pod that does not exist — and the file is no evidence
  either way, a manifest refused by a validator or by `compose` parsing perfectly on the next read.
  No services, no ports and no `ref` follow from that, `repos` names the primary repo alone, and
  the broken-manifest `warning` is suppressed with it
  ([issues-channel.md](../state/issues-channel.md)).
- **`capabilities.fleetAdmin.enabled` is `false`**, and no gap warning rides with it: the floor pod
  was composed from no manifest, so the env is not asking
  ([fleet-admin.md](../../../docs/platform/fleet-admin.md)).
- **`capabilities.capacityExempt.enabled` is `false`**: there is no manifest to read the key from,
  so a recovery env counts against its node's cap like any other
  ([admission.md](admission.md#a-capacity-exempt-env-holds-no-slot-d290)).
- **`capabilities.github` is `none`**, the grant the floor pod was actually composed with. The
  projection's grant is **two-way, not three**: a manifest it could read answers it, and every
  manifest-less env is `none`. Nothing re-derives a level from deployment configuration, so no
  `defaultManifest.github` an operator raises under a running recovery env can move that env's card
  ahead of its pod ([reconcile-from-cluster.md](../state/reconcile-from-cluster.md)).
- **One `error`-severity entry** carrying the refusal verbatim, derived from the mode and from
  nothing else — not from the presence of a refusal string, and not from the env's status, so it
  rides for exactly as long as the env is in recovery.
- **`Environment.mode` on the wire.** Every consumer's recovery banner keys off that field, never
  off the prose of the entry; the entry renders through the one generic issues channel like any
  other (D165).

`mode` is part of the projection the change gate compares
([../surfaces/change-reconciler.md](../surfaces/change-reconciler.md)), so a card whose mode moved is a card to re-render
in its own right rather than by way of the issue it derives.

## A recovery env's config is void as evidence for dead weight

Both [dead-weight](../state/shared-repos.md) passes read the mode rather than the file:

- **Shadowed** (per-env) is skipped entirely. The floor declares no `repos`, so the env carries no
  `/work/<path>` overmount and nothing there is shadowing anything; the copy the refused file would
  name is the live tree the dev is working in, and reporting it would offer that tree to the bulk
  Clean up. Keyed on the durable mode, a merely *stopped* recovery env is skipped too, rather than
  becoming deletable the moment its pod goes away.
- **Orphaned** (project-wide) is suppressed for the whole project, through the existing fail-safe
  rather than a second rule: the index cannot learn which repos a recovery env still shares, so that
  env is treated exactly like an unreadable sibling and marks the project's share union incomplete.

## Leaving recovery takes a new pod

The fix is made from inside the environment — that is what the floor buys — and applying it takes a
bring-up: a [restart](restart.md), or a Stop followed by a Start. A recovery env is **running**, so
`restart` is available from inside the floor pod: it re-reads the fixed file, composes it and
stop→starts, and the next bring-up writes the mode from its own outcome.

A fix that is not a fix costs nothing on that path. Restart validates before it stops anything, so a
file that still does not compose is refused `422` with the composition error while the floor pod
keeps running and the mode is untouched — the dev reads the error and tries again. Reached the other
way, through a Stop and a Start, the same file is refused inside the bring-up instead and the env
simply re-enters recovery.

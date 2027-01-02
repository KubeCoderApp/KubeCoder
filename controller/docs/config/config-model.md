# Configuration model

The chart-delivered controller config file (`config.py`) — what it carries, why an unknown key
refuses startup, and what `load_config` guards before the process serves anything. The two reusable
catalogs registered on it are [catalogs.md](catalogs.md); the per-deployment values that live in the
pod environment instead of the file are [settings.md](settings.md).

## Config models are not wire models

Two families of Pydantic model meet in the controller. The request/response and event bodies are
**not** defined here: they live in the `kubecoder-contracts` package and are imported, so changing
one changes that package plus every consumer in the same commit
([change-discipline](../../../docs/conventions/change-discipline.md), and the package's own
[docs](../../../packages/kubecoder-contracts/docs/index.md)). The config family (`ControllerConfig`,
`ProfileConfig`, `ServiceConfig`, `ToolchainConfig`, `SambaConfig`, `ExposureConfig`) is
controller-private and reaches no wire: its base is `ConfigModel` — `to_camel` aliasing, so
authoring keys are camelCase like Kubernetes' own (`mainContainer`, `codeTunnel`, `defaultProfile`)
while fields stay snake_case — plus `populate_by_name` and `extra="forbid"`.

## The file is a values ConfigMap (D058)

`load_config` reads YAML from `KUBECODER_CONFIG` (default `/etc/kubecoder/controller.yaml`), a
ConfigMap the chart renders from its values and mounts. It holds the versioned, controller-owned
definitions: the profiles and `defaultProfile`; the service and toolchain catalogs; the namespace
`whitelist` and the `github` block — `apiBaseUrl` ([repo-discovery.md](repo-discovery.md)) beside
the `cloneHost` the clone is built on ([provisioning.md](../lifecycle/provisioning.md)); env-pod
`placement` ([node-placement](../../../docs/platform/node-placement.md)); `storage` (the ZFS mount
and host paths, the shared home's user and uid), `images`, the `digestRegistries` a bring-up
resolves facility images on
([pod-composition.md](../kubernetes/pod-composition.md#facility-images-are-composed-by-digest-and-no-pull-policy-is-forced-d274)),
the optional `samba` and `kaniko` blocks and the always-present `sshd` and `codeTunnel` ones; the
per-node admission caps with the default for a node without one
([admission.md](../lifecycle/admission.md)) and `defaultManifest`; the `kubeconfigs` this deployment
projects under `~/.kube` (D085,
[secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)); the deployment-wide `secrets`
and `env` maps every env's dev container receives, catalog secrets and plain values (D275,
[pod-env.md](../kubernetes/pod-env.md#deployment-wide-catalog-secrets-d275); D280,
[pod-env.md](../kubernetes/pod-env.md#deployment-wide-plain-values-d280)); `internalBaseUrl`, and
the optional `externalBaseUrl` ([own-address.md](../architecture/own-address.md)) and
`headlampLogsUrl`; the optional `sandboxAppArmorProfile`, the node-loaded AppArmor profile stamped
on every container a sandboxed headless session's box is built in
([pod-composition.md](../kubernetes/pod-composition.md#the-sandbox-apparmor-profile-is-stamped-over-an-authored-one-d294));
the `exposure` block that names and publishes an environment
([env-exposure.md](../kubernetes/env-exposure.md)); `maxTunnels`
([tunnel-reservations.md](../lifecycle/tunnel-reservations.md)); the optional `timers` block, whose
`runTimeoutMinutes` bounds every run's turn, a timer's or a prompt run's, and whose `overflowSlots`
and `queueMinutes` are a scheduled run's start above a node's cap and its wait for a slot
([runs.md](../timers/runs.md)); and the projected `timezone`, which timers also read `cron` in
([store.md](../timers/store.md)). It does **not** carry the secret catalog — the admissible secret
names are the key set of the live catalog Secret, read per composition
([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)), so only that Secret's *name*
is configured and it is an operational setting rather than a file key.

**`extra="forbid"` couples the chart to the controller.** A key the chart renders must exist on the
model, and a config that authors a key the model does not define refuses to start rather than
booting with the operator's intent silently dropped — the two either agree or the controller does
not run.

Two consequences follow for a new key, and they are different claims. The narrow one is mechanical:
a key the chart does not render **at all** is *forced* to be optional-with-default — `timezone`
and `codeTunnel` are two — because no chart tail could ever supply it, so a required one could never
boot. The wider one is the standing rule for a key the chart *does* render but whose chart tail is
operator-gated (**D191**): **declare it optional-with-default.** A default is not a safety guarantee
on its own — `extra="forbid"` rejects an unknown key *before* any default is consulted, so a default
answers only the missing-key direction — but a default plus a direction-dependent deploy ordering is
what keeps a coupled change out of a crashloop.

### The order in which a key and its value land

The field ships in the controller image and the value in the chart, so wherever the two reach a
deployment one after the other, the controller starts once on the state between them. It reads its
config once, at startup, and one that refuses to start is an outage: the Deployment rolls under
`strategy: Recreate`, so the old pod is gone by then.

| Change | First | Then | What the deployment runs in between |
| --- | --- | --- | --- |
| Add a key that defaults | the image with the field | the chart with the value | the new controller, on the default |
| Remove a key that defaults | the chart without the value | the image without the field | the old controller, on the default |
| Add or remove a key with no default | no order works | | a controller that refuses to start |

The reverse of either of the first two puts a key in front of a model that does not define it, which
is the refusal above. What the order leaves open:

- **The default is live in between**, so it has to be a safe resting value and never a placeholder
  that satisfies the model.
- **The order vouches for the key's presence, not for its value.** A value the model or a startup
  guard refuses stops the controller whenever it arrives.

**Required-with-no-default stays legal** and pays for it with the window in the last row, unless the
image and the chart land in one step. `internalBaseUrl` is that case as it stands: required and
chart-delivered.

## Profiles and the dev container (D030)

`profiles: dict[str, ProfileConfig]` is the deployment's set of env shapes, one named by
`defaultProfile`, and `GET /profiles` serves each one's name and dev-container memory limit. A
profile carries three keys — `mainContainer`, the setup-wide `env` list (D167,
[pod-env.md](../kubernetes/pod-env.md)) and `homeOverlays`, the per-env persistent home dirs every
env on it gets, default empty (D191): the dirs the dev image's own tools write
([home-and-overlays.md](../kubernetes/home-and-overlays.md#which-dirs-are-persistent-d096d115d308)).
`ControllerConfig.profile(name)` resolves a name against the set, falling back to the default for
`None` and raising `KeyError` for an unknown explicit name — a case composition never reaches, since
`validate_catalog_names` refuses an unknown manifest `profile` at the head of compose
([manifest-guards.md](../lifecycle/manifest-guards.md)).

**`mainContainer` is raw Kubernetes YAML** (D030) — a `dict[str, Any]` the composer copies and fills
in ([pod-composition.md](../kubernetes/pod-composition.md)), so there is one authoring format for
everything in the pod and no invented Pydantic mirror of a k8s container. Its
`resources.limits.memory` is the single source of the env's memory figure (`profile_memory_limit`) —
what `/profiles` advertises, and the prospective size `/capacity` shows for an env with no pod. That
is why the startup guard makes it mandatory: defaulting it would silently invent the number an
operator sizes an environment by. It is the dev container's limit alone, so it is *not* what
`/capacity` reports for a running env ([admission.md](../lifecycle/admission.md)).

## A profile does not list capabilities (D161)

A profile carries no `capabilities` list, and nothing asks one whether an env *has* Claude Code or a
code tunnel. Claude Code is a **primary feature of the system** — every env has it — and what a
deployment does switch is switched for every env it composes, so a per-profile listing carries no
information either way, and a listing that always says the same thing only invites code to branch on
it. Two things follow:

- **A composition gate is deployment-wide, never per-profile.** The tunnel block is composed where
  `controllerConfig.codeTunnel.enabled` says so and the sshd block where `controllerConfig.sshd`
  does (both below) — every env pod or none. A profile's own keys shape the pod that gets
  composed — its dev container, and the env vars merged onto it — never which capability blocks go
  into it, so no profile key is read to answer whether a capability exists. Both blocks stay
  *optional* on `WorkerEnvConfig`
  ([env-configmap.md](../kubernetes/env-configmap.md)): absence is the wire signal, and the worker's
  `409 capability-unavailable` is the right answer to an env config carrying no such block.
- **The env `capabilities` object is live state and deployment switches, not a profile listing** —
  `codeTunnel.enabled` / `autoStart` / `state` / `url`, `github.level`, `fleetAdmin.enabled`,
  `capacityExempt.enabled`, `samba` (D170) and `sshd`.
  `ProfileItem` on `GET /profiles` carries no capability array, and no
  entry here is a value-free boolean: `codeTunnel.enabled` and `sshd.enabled` mirror their
  deployment switches on samba's terms, and neither is the whole block — the worker-derived `state`
  and the projected `url` ride beside them.

Two unrelated things share the word and are untouched: the **manifest's** own `capabilities` (the
github level and the `fleetAdmin` and `capacityExempt` switches, plus the deployment's kubeconfig
grants, D085) and the **worker's** capability routes.

## The Samba block (D139)

`samba: SambaConfig | None`, and **its presence is the deployment-wide on/off switch**: absent, no
env pod gets a samba sidecar; present, every env pod does
([sidecars.md](../kubernetes/sidecars.md); the feature itself is
[samba-work-share](../../../docs/platform/samba-work-share.md)). The chart delivers all four values
and the controller adds none — `image`, `configMap` (`smb.conf` plus the make-users init script),
`credentialSecret` (a dedicated single-key Secret), and a raw `resources` dict. The ConfigMap and
the Secret are referenced **by name only**; `resources` passes to the sidecar verbatim like a
catalog `container`, and is limits-only by convention because the composer books every composed
container's memory request at 0 (D124, [pod-composition.md](../kubernetes/pod-composition.md)).
`assert_memory_limits` still guards its `limits.memory` — wrapped in a container-shaped dict so one
extractor serves every guarded container, and skipped when the block is absent.

## The SSH transport block

`sshd: SshdConfig`, and unlike samba's block and the image builder's, **presence is not the
switch** — its own `enabled: bool = False` is, so the field is `Field(default_factory=SshdConfig)`
and never `None`.
That shape is D191's, not samba's: the key ships one release ahead of the chart values that set it,
so a deployment genuinely runs on the default in between and the default has to be a working resting
value, not a placeholder. Every reader gets an `SshdConfig` and none writes a presence check.

Three keys. `enabled` composes the transport into **every** env pod or none — deployment-wide, no
per-env override and no start/stop ([pod-composition.md](../kubernetes/pod-composition.md)).
`authorizedKeys` is OpenSSH public-key lines passed to the worker verbatim, read once at env start,
so an edited list takes effect on the next roll like every other value in this file. `stepCa`
(`caUrl` + `provisioner`) is optional: with it the controller signs each env's host key against the
deployment's step-ca, without it every env shows one shared bare key and clients TOFU once per
address ([ssh-host-identity.md](../state/ssh-host-identity.md)).

`stepCa` carries **no root PEM and no password**. Both reach the process from its pod
environment instead: the root certificate as a *path* the deployment mounts and names
(`KUBECODER_STEP_CA_ROOT`), so rotating the CA is a deployment change and no certificate is baked
into the image, and the provisioner password from a Secret, because a plain ConfigMap is no place for a
secret ([settings.md](settings.md)). A configured block **requires both**, the root naming a file
the controller can read, **and `exposure.dnsSuffix`**, since a certificate holds the env's DNS name —
the startup guard below is where a block missing any of the three is refused.

## The code-tunnel block (D219)

`codeTunnel: CodeTunnelConfig`, on `sshd`'s shape: its own `enabled: bool = False` is the switch,
so the field is `Field(default_factory=CodeTunnelConfig)`, an absent block is exactly a disabled
tunnel, and no reader writes a presence check. Not for D191's reason, though — the default is no
state in between but what a deployment that never writes this key runs on. It is the **only**
place a tunnel is configured — a repo manifest cannot ask for one and neither can a profile.

Two keys. `enabled` composes the worker input's `codeTunnel` block into **every** env pod or none
([pod-composition.md](../kubernetes/pod-composition.md)), and it is what
`capabilities.codeTunnel.enabled` reports; where it is off nothing claims a reservation
([tunnel-reservations.md](../lifecycle/tunnel-reservations.md)). `autoStart` is meaningful only under
an enabled tunnel — true starts it with the pod, false leaves the on-demand start over the API. Why
a deployment opts in rather than getting one per env is
[the worker's code-tunnel doc](../../../worker/docs/capabilities/code-tunnel.md).

## The image-builder block (D199)

`kaniko: ImageBuilderConfig | None`, authored under that key because the chart names the block after
the executor it carries, while everything the operator and the agent touch — the manifest key, the
worker flag, the socket variable — is spelled `imageBuilder`. Unlike samba's, its presence is only
**half** the switch: it says the deployment *can* build, and an environment's own `imageBuilder: true`
says it *does* ([image-builder.md](../../../docs/platform/image-builder.md)).

All three keys are chart-delivered and the controller adds none: `image`, a raw limits-only
`resources` dict guarded like samba's, and `executorFlags`. That last one is **required rather than
default-empty** — an empty list is legal and means "no flags", but a chart that forgot the key must
refuse startup rather than compose a builder whose executor cannot reach the registry, since the
list is where the deployment's registry policy lives. Keeping the flags here rather than in the
worker is the point: changing one is a chart change, never a worker release.

## Startup guards

`load_config` refuses to return a config it cannot vouch for, and `main()` logs the resulting
`ConfigError` and exits 1: a bad chart value surfaces at deploy, in one message, rather than at the
first create. A model-level `ValidationError` is wrapped into that same `ConfigError`.

- **`defaultProfile` names a defined profile**, so `ControllerConfig.profile`'s fallback cannot
  miss.
- **`assert_memory_limits`** — every profile `mainContainer`, every catalog service and toolchain
  `container`, the samba `resources` and the image builder's `resources` set
  `resources.limits.memory`, and **no** toolchain
  `container` declares `command` or `args` ([catalogs.md](catalogs.md)). Offenders across both rules
  accumulate into one error.
- **`assert_profile_env_names`** — a profile `env` entry may not name a platform-owned variable,
  repeat a name within its profile, or use a name that is not a valid POSIX environment-variable
  name (D167, [pod-env.md](../kubernetes/pod-env.md)). Offenders accumulate per rule, so an operator
  fixing chart values gets every offending entry at once, not one more per redeploy.
- **`assert_profile_home_overlays`** — each profile's `homeOverlays` must pass the manifest's
  single-component rule (`kubecoder_contracts.is_valid_home_overlay`) and then, as a list alone, the
  composer's derived-volume-name rules (`podcomposer.home_overlay_problem`). Both are imported rather
  than restated, so a profile that loads is one no env on it is refused for by its own overlays, and
  the recovery pod, which composes with the default profile's, always composes
  ([home-and-overlays.md](../kubernetes/home-and-overlays.md#rejections-and-what-is-a-silent-dedup)).
  Every offending profile is reported in one error.
- **`assert_sshd_config`** — an `sshd` block with `enabled: true` and an empty `authorizedKeys` (a
  listener nobody can authenticate to), and an `sshd.stepCa` block not matched by all of
  `exposure.dnsSuffix`, `KUBECODER_STEP_CA_PROVISIONER_PASSWORD` and a `KUBECODER_STEP_CA_ROOT`
  naming a file the controller can read ([settings.md](settings.md)). Every offence accumulates into
  one error. The two variables are why `load_config` takes an `environ` mapping at all — no other
  guard reads outside the file — and the root one reads the filesystem besides, because a chart that
  renders the variable empty is byte-identical to a deliberate unset, so only the file itself
  separates a deployment that named its CA from one that did not. Refused rather than degraded
  because a `stepCa` missing either variable would fall back to the bare-key path that exists for a
  **CA outage** — the operator would see a working transport and never learn the certificate was
  never requested — and without a suffix there is no name for a certificate to hold. A disabled
  block with no keys is the resting default and refuses nothing.
- **`assert_service_secret_env_names`** — a catalog service's `secrets` key becomes its sidecar's
  env-var name verbatim, so it must be a valid POSIX environment-variable name and must not repeat a
  name that entry's own `container.env` already declares ([catalogs.md](catalogs.md), D196). Neither
  a `secrets` key nor a `container.env` name may carry the `KUBECODER_` prefix (D106): the composer
  sets `KUBECODER_ENVIRONMENT_ID` on every service sidecar, and that is the one platform variable a
  service holds, so a catalog entry can neither replace it, duplicate it, nor add another
  ([sidecars.md](../kubernetes/sidecars.md#a-service-may-mount-work-and-every-service-learns-its-env-id-d289),
  D289). The collision rule exists because the API server does not catch it: the composer appends
  the `secretKeyRef`s after the authored `env`, and a container carrying one name twice is accepted
  with the last entry winning, silently replacing the authored value. The same guard is where a
  service's `container.env` gets its **only** shape check: a service `container` is a raw
  unvalidated dict (D029), unlike a toolchain's, whose model validates the list itself
  ([catalogs.md](catalogs.md)), so an entry that is not a mapping — a bare scalar where the chart
  meant a name/value pair — carries no name for the collision rule to read. It is refused and quoted
  in the message rather than surfacing as an `AttributeError` traceback. That walk covers **every**
  service, not only the ones declaring `secrets`, because the `container.env` read always did.
  Offenders accumulate per rule. The catalog **key** the name maps to carries no shape rule at all,
  and is deliberately not checked here: the catalog is live where this load is not, so a key the
  live catalog lacks refuses the environments selecting that service, never the controller's own
  startup ([manifest-guards.md](../lifecycle/manifest-guards.md)).
- **`assert_deployment_env_names`** — a deployment-wide `env` or `secrets` name becomes an env-var
  name on every env's dev container verbatim, so it must be a valid POSIX name, must not be
  platform-owned — the rule `assert_profile_env_names` applies, because these entries sit below the
  platform block and a platform name there would silently replace `HOME`, `GH_TOKEN` or a
  `KUBECODER_` variable — and must not repeat a name some profile's `env` declares, nor be declared
  by both maps, either being the deployment declaring one variable twice (D275, D280,
  [pod-env.md](../kubernetes/pod-env.md#deployment-wide-catalog-secrets-d275)).
  A repo manifest's names are not checked here: the repo's declaration wins for its own env. The
  catalog **key** is unchecked for the reason above, and a key the live catalog lacks makes the
  catalog unusable for every environment ([manifest-guards.md](../lifecycle/manifest-guards.md)).
  Offenders accumulate into one message.
- **`externalBaseUrl` and `internalBaseUrl` are http(s) origins with a host** (D089/D102) — a port
  and a path are fine and the value is never mutated, but a scheme-less or host-less one refuses
  startup rather than minting an untappable link or handing the env pod a base URL it cannot dial. An
  empty `externalBaseUrl` is a missing one, which has a meaning of its own
  ([own-address.md](../architecture/own-address.md)); an empty `internalBaseUrl` is refused.
- **A `kubeconfigs` entry names one file, one volume and no reserved grant** (D085) — each `file`
  must be a bare name (no `/`, and neither `""`, `.` nor `..`), each `catalogKey` a DNS-1123 label
  of at most 63 characters — `DNS1123_LABEL`, the one shared shape `podcomposer` also checks its own
  derived names against, unbounded in itself so each caller pairs it with its own ≤63
  ([mounts.md](../kubernetes/mounts.md)) — no two entries may repeat a `file` or a `catalogKey`, and
  a `grant.name` may not be one of the fields `ManifestCapabilities` declares (`github`, and
  `fleetAdmin` and `capacityExempt` under either spelling — the reserved set is derived from the
  model's own field names and aliases rather than written out, so a built-in added there tomorrow is
  reserved here with no edit). Every offence in the list accumulates into one message. The rules are
  what composition and the manifest need of the list: an entry becomes a pod volume named after its
  catalog key **verbatim** and a subPath mount at `~/.kube/<file>`, so a repeat or a key that is no
  legal volume name composes a pod the API server refuses on every environment, and a separator in
  `file` mounts outside `~/.kube`; and a manifest writing a built-in such as `capabilities.github`
  sets that declared field rather than a free-form grant, so an entry granted under a reserved name
  could never be overridden and would sit on its deployment `default` forever — refused at load,
  where the deployment's own declaration is at fault
  ([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)).
- **`github.cloneHost` is a bare host name** (D135) — a scheme, a path separator or whitespace
  refuses startup. Every reader concatenates it into `https://<host>/`, so a value carrying any of
  them builds a prefix no URL can match, and the clone would silently run token-less while every
  shared-repo URL was refused ([provisioning.md](../lifecycle/provisioning.md)).
- **A `digestRegistries` entry names a bare, unique host** (D274) — a `host` carrying whitespace or
  a `/` (so any scheme or path) refuses startup, and so does a host two entries repeat. The host is
  compared verbatim with the part of an image reference before its first `/`, so a malformed one
  would match no reference and resolve nothing, silently
  ([pod-composition.md](../kubernetes/pod-composition.md#facility-images-are-composed-by-digest-and-no-pull-policy-is-forced-d274)).
- **`exposure` is validated on the model itself** — a `dnsSuffix` that is set must be a lowercase
  dotted DNS name carrying no leading or trailing dot, within RFC 1123's length bounds (≤63 per
  label, ≤253 whole), and without one no template of either map may name `{host}`, which is a DNS
  name; each annotation map's keys must be Kubernetes qualified names; and each template must
  **render** against the placeholders its own map owns, trial-rendered at load rather than parsed.
  Rendering refuses an unknown placeholder and every other shape that cannot substitute,
  `{host:{port}}` included, which a parse reads as naming `host` alone. Any offence refuses startup
  rather than minting unreachable names, an annotation the API server rejects, or a failing
  substitution, for every environment composed after it
  ([env-exposure.md](../kubernetes/env-exposure.md)).
- **Per-toolchain field validation** runs on the model itself ([catalogs.md](catalogs.md)).
- **`sandboxAppArmorProfile`, when present, is not empty** — a field constraint on the model: the API
  server rejects a `Localhost` profile with an empty `localhostProfile`, so an empty name refuses the
  controller's start rather than every environment's.

`timezone` and `headlampLogsUrl` are the deliberate exceptions — operator-owned verbatim
pass-throughs, never validated. A bogus timezone is projected as-is, and a logs template carrying no
`{env_id}` token redirects to itself ([api-boundary.md](../architecture/api-boundary.md), D171).

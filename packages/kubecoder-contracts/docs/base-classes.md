# The model bases

Every model inherits one of two bases, chosen by which side of the wire it lives on. The base fixes
the JSON key casing, so it also decides whether a field needs an explicit alias.

## `CamelModel` — every HTTP model

`_base.py`. `model_config` sets `alias_generator=to_camel`, `populate_by_name=True`, and
`extra="forbid"`. Fields are declared **snake_case**, parse from either form, and serialize
**camelCase**; FastAPI serializes response models `by_alias` by default, so the wire stays camelCase
with no per-route effort. `extra="forbid"` closes the contract — an unknown key is rejected, not
ignored. `UsageReading.answer` is a plain `dict[str, Any]` holding another service's JSON, so neither
rule reaches inside it: its keys cross the wire as that service spells them.

## `ManifestBase` — the repo-owned YAML files

`manifest.py`. The manifests (`.kubecoder/config.yaml`, `.kubecoder/project.yaml`) are hand-authored
in plain lowercase YAML, so this base sets `extra="forbid"` + `populate_by_name=True` and
deliberately installs **no** alias generator. Its fields are used exactly as declared.

`ManifestCapabilities` is the one model that reopens it, with `model_config =
ConfigDict(extra="allow")`. Past its declared fields — `github`, `fleetAdmin` and `capacityExempt`,
KubeCoder's own built-ins — the block's keys are the deployment's kubeconfig **grants** (D085),
named by `controllerConfig.kubeconfigs` entries — a set this package cannot see, so it cannot close
over it. Declaring a field here is what makes a capability a built-in rather than a grant: the
controller reserves the declared aliases against grant names, so no deployment can claim one.
`.grants` returns the authored keys as a `dict[str, bool]`; what a grant key may hold, and who
refuses a name no deployment declares, is [manifest-validation.md](manifest-validation.md).

## `Problem` is neither

`problem.py` subclasses `BaseModel` directly. It too needs `extra="allow"`, because RFC 9457
extension members — the admission gate's `node` / `runningEnvironments` / `maxEnvironments` /
`overflowEnvironments` / `overflowSlots` figures, for instance — ride along on the error body, and a
closed model would drop them. Its four fields are single words, so it gains nothing from an alias
generator either. It is the only model outside the two bases.

## When a field carries an explicit `alias=`

- On a **`ManifestBase`** model an alias is *mandatory* for every multi-word authoring key, since
  there is no generator to produce one: `sslOffload`, `workingDir`, `shmSize`, `activationWrapper`,
  `imageBuilder`, `homeOverlays`. This is boilerplate, not a deviation.
- On a **`CamelModel`** an alias is written *only* when `to_camel` would produce the wrong wire key.
  There is exactly one such field in the package: `Endpoints.load_balancer_ip`, aliased to
  `loadBalancerIP` because the generator yields `loadBalancerIp`. Never hand-write a camelCase field
  name to dodge the generator — declare snake_case and alias.

## Models are not frozen

No model sets `frozen=True`. Mutability is by design: the controller builds an `Environment` up
incrementally as it reconstitutes an env from cluster state, and the tests mutate instances rather
than rebuilding them.

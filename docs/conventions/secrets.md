# Secrets

KubeCoder never hand-rolls a Kubernetes Secret. Every secret is materialised by the **External
Secrets Operator** from OpenBao into a namespace Secret, and reaches a pod **by reference** — the pod
spec names the Secret and the key, and the kubelet resolves it (D031). No value is copied into a pod
spec, and of a secret an environment holds the controller keeps only a checksum
([below](#a-changed-value-reaches-a-running-environment-at-the-controllers-next-start-d312)).

The rule for adding one: **put it in the ESO catalog, then name it** — in the repo manifest's
`secrets:`, as a dev-container variable, or its `secretFiles:`, as a file on the dev container and
every tool sidecar
([secrets-and-kubeconfig.md](../../controller/docs/kubernetes/secrets-and-kubeconfig.md#secret-files-d279)),
or in a `controllerConfig.services` entry's `secrets:`, for that service's sidecar
([catalogs.md](../../controller/docs/config/catalogs.md)). Never create a Secret
directly, never bake one into an image or a config file. There is no controller-side list to update
alongside it and no redeploy — the key becomes admissible as soon as ESO has materialised it. (The
chart-side declaration is itself a chart edit, so that half does take a deploy; the *key* still does
not.)

## The wiring

KubeCoderDeploy's `chart/templates/externalsecrets.yaml` is a one-line `include` of the shared
`homelab-shared.externalsecrets` helper; the chart default `externalSecrets.secrets` is `{}` and a
stage renders with exactly **one** stage file, so every leaf must be declared in that repo's
`config/{dev,prd}/values.yaml` — an undeclared leaf renders no ExternalSecret at all. All of them
resolve through the `openbao-prd` ClusterSecretStore on a 1h refresh. `targetName`s are
namespace-local and identical across stages; isolation is by namespace.

Two shapes of entry:

- **The catalog** — one OpenBao leaf (`eso/prd/kubecoder/<stage>/catalog`) extracted **whole**, with
  no per-property `data:` list, into the Secret `kubecoder-secret-catalog`. This is the bounded
  key-set the controller admits and projects into env pods.
- **The control plane's own secrets** — one leaf, one named property, one Secret each:
  `bot-token`, `client-token-bot`, `client-token-mcp`, `mcp-auth-token`,
  `github-token` (the controller's clone token, projected onto the controller Deployment as
  `KUBECODER_GITHUB_TOKEN`),
  `step-ca-provisioner-password` (the password of `kubecoder-jwk`, KubeCoder's own provisioner on
  the homelab step-ca, projected onto the same Deployment as
  `KUBECODER_STEP_CA_PROVISIONER_PASSWORD`), and `samba-users`. That last one is deliberately
  **not** stage-pathed: it reads the shared `shared/samba/users#pvginkel` credential, which has no
  dev twin. The step-ca one is stage-pathed but not stage-*split* — one provisioner serves both
  stages, so the two leaves carry a single value ([stages.md](../operations/stages.md)). It is also
  only half of what a configured `sshd.stepCa` needs: the CA root certificate the controller reads
  beside it is a chart-shipped ConfigMap rather than a leaf
  ([controller-pod-containers.md](../platform/controller-pod-containers.md#the-pods-volume-set)).

A control-plane entry that also carries **`clientName: <name>`** is a surface-① client credential.
The controller Deployment ranges over the same values map and renders a
`KUBECODER_CLIENT_TOKEN_<NAME>` for each one, taking the Secret and the key from that entry — so a
single declaration both creates the leaf and registers the client with the controller
([auth.md](../../controller/docs/architecture/auth.md)). That is what makes revoking a
chart-provisioned client one deletion in one stage's values file, reaching the leaf, its Secret and
the controller's variable together and structurally unable to touch another client's. It is also why
each client takes a leaf of its own rather than sharing one carrying two properties. Only the two
control-plane clients are declared this way; every other named client's credential is **minted by
the controller** and never reaches OpenBao at all
([client-credentials.md](../../controller/docs/architecture/client-credentials.md)).

The controller's references to those Secrets are the chart's only **`optional:`** ones. A declared
entry whose OpenBao path is unseeded materialises no Secret, and the controller has to boot with that
client simply unregistered rather than fall into `CreateContainerConfigError`. The client's own
Deployment keeps a hard reference: a client without its credential is meant not to start.

Because the catalog is extracted wholesale, **an OpenBao property name becomes the Secret key
verbatim**. It must therefore be a valid Secret key — `[-._a-zA-Z0-9]+`, per the Kubernetes API. A
property carrying a space, a slash or a colon is not merely skipped: it is a key the Secret cannot
represent, so the failure is the whole catalog's, not that one entry's. Name catalog properties the
way you would name the environment variable they feed and this never arises.

**The catalog's contents are deliberately not enumerated** — not here, not in the chart. A second
listing would have nothing left to be checked against, so it could only drift. To see what the
catalog holds, read the leaf.

## The controller has no OpenBao identity

It does not read OpenBao at all; it references the ESO-materialised Secret. Composition reads that
Secret's **key set and nothing else**, live, one cluster read per composition with no cache — the
admissible names *are* those keys, which is why a manifest can name a key the moment ESO materialises
it, and why caching would make the delay between an ESO update and admission unpredictable.

So seeding, rotating and adding **OpenBao** entries are operator/ESO actions, never controller
actions. What the controller generates itself never goes near this plane: the per-env tokens and
checksum key in the one Secret it creates per environment
([secrets-and-kubeconfig.md](../../controller/docs/kubernetes/secrets-and-kubeconfig.md)), and the
minted surface-① client credentials, which live hashed on the ZFS share and in no Secret at all
([client-credentials.md](../../controller/docs/architecture/client-credentials.md)).

## A changed value reaches a running environment at the controller's next start (D312)

A variable, a kubeconfig and the samba credential reach a container only as it starts, so a rotation in
OpenBao changes nothing in a pod that is up, also once ESO has synced it. The controller closes that
gap when it starts: it restarts the running environments that hold a value which has changed, and
leaves the others up. To tell, it reads the values each environment's pod references and compares
checksums of them, the only use it makes of one
([secret-checksums.md](../../controller/docs/kubernetes/secret-checksums.md)).

So whoever rotates a secret that environments hold waits for the ESO sync, then restarts the
controller:

```bash
kubectl -n <namespace> rollout restart deployment/kubecoder-controller
```

A `secretFiles` key needs none of this, because the kubelet refreshes the file in the running pod.

## Who declares a key decides how it fails (D176)

The catalog being declared once removes the old drift between two hand-synced lists. What replaces
that list is a demarcation on a single axis — **who declares the key** — and nothing else: not how
important the key is, and not which mechanism projects it.

- **Names a repository's manifest declares** — `profile`, a `services` entry, a `secrets` value, a
  `secretFiles` entry, a `tools[].use`, the `github-rw` key a `github: rw` capability needs — are
  admitted against their catalogs, and one that does not resolve **refuses that environment's next
  transition** rather than being composed around: a `422` on a running env's restart, the recovery
  floor on every cold path (D208,
  [manifest-guards.md](../../controller/docs/lifecycle/manifest-guards.md)).
- **Keys a catalog *service entry* declares** — the operator's own `secrets:` map on a
  `controllerConfig.services` entry (D196) — refuse on the same terms, and refuse the **whole
  environment** rather than one variable: a sidecar started minus one of its declared secrets is
  healthy-looking and broken on every request. The manifest is blameless here; selecting the service
  is what makes that entry's keys the environment's problem.
- **Keys the deployment declares for its kubeconfigs** — every `controllerConfig.kubeconfigs`
  entry's `catalogKey` — are a **hard deployment requirement**, required of the catalog as a whole
  rather than per environment. There is no per-key special-casing and no gating on whether a given
  environment happens to be granted one: a deployment that declares a file its catalog cannot
  supply is broken for every env that would be granted it. A missing one raises
  `CatalogUnavailable` and composition fails.
- **Keys the deployment declares for every environment** — the values of the deployment-wide
  `controllerConfig.secrets` map, env-var name → catalog key, each projected onto every
  environment's dev container (D275,
  [pod-env.md](../../controller/docs/kubernetes/pod-env.md#deployment-wide-catalog-secrets-d275)) —
  are a hard deployment requirement on the same terms, required even
  of an environment whose manifest declares that variable itself and so receives its own entry
  instead. The map arrives only with a deploy, so a bad key lands every running environment on the
  recovery floor at that deploy's upgrade roll.

Those two declarations are the deployment's required key set, derived from them rather than
re-listed, so what the catalog must hold and what the composer projects cannot drift; a deployment
declaring neither requires nothing. A catalog missing one of its keys raises `CatalogUnavailable`,
and so does a catalog that cannot be read **at all** — absent, or any API failure. That case is
deliberately never collapsed into an empty key set, which would silently strip every secret from
every environment in the fleet on one bad read. A Secret that reads fine with no keys is the
missing-key case, not the unreadable one. A restart answers `503 secret-catalog-unavailable`
([errors.md](../../controller/docs/architecture/errors.md)); a bring-up has an environment to deliver
and takes the refusal into
[recovery mode](../../controller/docs/lifecycle/recovery-mode.md) instead, the floor pod it composes
needing no catalog key at all.

This **amends D031** rather than replacing it: ESO still materialises the catalog, the controller
still projects by reference and still holds no OpenBao identity. What is new is that the declaration
is singular and the admissible set is derived from it.

## GitHub tokens are classic PATs

The `github` capability has exactly two levels, `none` and `rw` (`GithubLevel`), because a
fine-grained PAT cannot be minted that is genuinely read-only across the repos KubeCoder serves —
fine-grained tokens do not work across organizations. A classic PAT has no per-repo scoping either,
so the controller's clone token reads **every** repo the owning user can see, public or private:
neither a repo's visibility nor an env's `github` level decides whether the controller-side clone
(D045) succeeds. Never make a test repo public to "sidestep token scoping" — that is a fine-grained
assumption which does not apply here.

Where each check sits in composition, and what an env pod actually receives, is
[secrets-and-kubeconfig.md](../../controller/docs/kubernetes/secrets-and-kubeconfig.md).

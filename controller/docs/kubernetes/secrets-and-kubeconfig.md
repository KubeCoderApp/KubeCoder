# Secrets & kubeconfig projection

The controller never copies a secret value (D031). The system-wide ESO model is
[secrets](../../../docs/conventions/secrets.md); this doc is what `PodComposer` actually projects into
an env pod.

## Secrets by reference

- The **per-env control-token Secret** (`{env-id}-control`) holds the control token
  (`stringData.controlToken`) and the surface-① self-action token (`selfActionToken`); the pod reads
  each by `secretKeyRef`. This is the one secret the controller materialises per env — superseding the
  earlier "re-materialise the whole per-env secret each start" approach (D018).
- **The tokens are stable for the env's lifetime (D128).** A bring-up **reuses** the existing tokens
  rather than rotating: it reads them back from the Secret (the control token via the shared
  `read_control_token` reader in `auth.py`, the self-action token via `read_self_action_token`) and
  reuses them, minting fresh **only** when the Secret is absent (a first create). Reuse-on-re-drive is
  what keeps a kept pod valid: the pod resolves its `secretKeyRef`s once at container start, so a
  re-drive that rotated the Secret under a pod the `create_pod` AlreadyExists no-op left in place would
  401 every controller→worker and self-action call. The re-drive re-applies the *same* values, so there
  is no desync. See [provisioning.md](../lifecycle/provisioning.md).
- **`GH_TOKEN`** (by the manifest's github level) and the manifest's **named secrets** are projected as
  env vars by `secretKeyRef` from the **ESO catalog Secret** (named by `catalog_secret_name`). To add a
  secret, add it to the catalog and name it in the manifest.
- **Values by reference; keys read.** The controller reads the catalog Secret's **key set** — and only
  its keys — to decide what it will admit: the admissible secret names *are* those keys, resolved live
  per composition (`SecretCatalog`), which is why a manifest can name a key the moment ESO materialises
  it with no config change. A catalog **value** is never read into the controller (D031); it reaches the
  pod only as a `secretKeyRef` the kubelet resolves.
- **The catalog must be readable, and must carry the controller's own keys.** Composition refuses when
  the Secret cannot be read at all (absent, or the API read fails) or when it omits one of the four
  keys the controller itself composes — `github-rw` and the three `kubeconfig*` files
  (`REQUIRED_CATALOG_KEYS`). All four are required regardless of whether a given environment happens to
  project one: they are what the deployment needs from ESO, not a per-env requirement. An unreadable
  catalog is never treated as an empty one — see
  [admission.md](../lifecycle/admission.md).

## Kubeconfig files (D085)

Each env can be granted Kubernetes access via projected kubeconfig **files**, not env vars. The base
`config` is projected for **every** env; two write grants (`config-dev-write`, `config-prd-write`) are
projected only when the env's effective grant is on. Each is a Secret volume selecting exactly its
catalog key, subPath-mounted as a single file under `~/.kube`.

The **effective grant** is resolved once (`_effective_grants`): the manifest's tri-state per-cluster
capability when set (explicit `true` or `false`), else the controller-global default
([config-model.md](../config/config-model.md)). That single resolution drives **both** which write
file is projected **and** the present-flags the worker is handed in `env.json`, so the worker never
lists a kubeconfig the pod didn't mount. The volume list and the mount list iterate the same projection
set, so a volume always has its matching subPath mount and vice-versa.

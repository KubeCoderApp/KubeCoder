# Secrets & kubeconfig projection

The controller never copies a secret value (D031). The system-wide ESO model is
[secrets](../../../docs/conventions/secrets.md); this doc is what `PodComposer` actually projects into
an env pod.

## Secrets by reference

- The **per-env control-token Secret** holds only the control token (`stringData.controlToken`); the
  composer mints it at bring-up and the pod reads it by `secretKeyRef`. This is the one secret the
  controller materialises per env — superseding the earlier "re-materialise the whole per-env secret
  each start" approach (D018).
- **`GH_TOKEN`** (by the manifest's github level) and the manifest's **named secrets** are projected as
  env vars by `secretKeyRef` from the **ESO catalog Secret** (named by `catalog_secret_name`) — by
  reference, never read into the controller. To add a secret, add it to the catalog and name it in the
  manifest.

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

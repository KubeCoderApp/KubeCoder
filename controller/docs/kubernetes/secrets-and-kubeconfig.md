# Secrets & kubeconfig projection

The controller never copies a secret value (D031). The system-wide ESO model is
[secrets.md](../../../docs/conventions/secrets.md); this doc is what `PodComposer` projects into an env
pod, and how the catalog behind it is read.

## Secrets by reference

- **The per-env control-token Secret** (`{env-id}-control`) is the one Secret the controller
  materialises per env (D018). It holds the worker control token (`stringData.controlToken`) and the
  surface-① self-action token (`selfActionToken`) under distinct keys, and the pod picks each up by
  `secretKeyRef` as `KUBECODER_CONTROL_TOKEN` / `KUBECODER_ENV_TOKEN`.
- **A bring-up reads those tokens back before composing**, through the shared `read_control_token` /
  `read_self_action_token` readers, and mints only when the Secret is absent, so a re-drive re-applies
  the same values (D128, [provisioning.md](../lifecycle/provisioning.md)). Both readers fail closed:
  an unreadable or undecodable value resolves to "no token" rather than raising.
- **`read_control_token` is the only control-token read there is.** The tunnel, session and project
  proxies and the best-effort rename and notification pushes all go through it, so the fail-closed
  posture is uniform: a `None` is the proxies' `502 worker-unreachable` — an unreadable token is a
  worker the controller cannot reach — and the two pushes simply skip, which is what their
  best-effort contract already promised. No caller reconstructs a raise around it, so a Kubernetes
  read failure never surfaces as a `500`.
- **`GH_TOKEN`** (by the manifest's github level, catalog key `github-rw`) and the manifest's **named
  secrets** are projected onto the **dev container** as env vars by `secretKeyRef` from the **ESO
  catalog Secret** named by `catalog_secret_name`. To add a secret, add it to the catalog and name it
  in the manifest.
- **A catalog service entry's own `secrets` map** is projected the same way, by the same
  `_catalog_ref`, onto **that service's sidecar** ([catalogs.md](../config/catalogs.md), D196). It is
  the deployment's declaration rather than the repo's, so it is not gated on the environment's
  `capabilities` the way `GH_TOKEN` is, and a key the live catalog lacks drops the service instead of
  omitting the variable.
- **Values by reference; keys read.** `SecretCatalog` reads the catalog Secret's **key set** — and
  only its keys — once per bring-up or sync, with no cache: the admissible secret names *are* those
  keys, resolved live, which is why a manifest can name a key the moment ESO materialises it with no
  config change, and why a cache would make the delay between an ESO update and admission
  unpredictable. A catalog **value** is never read into the controller; it reaches the pod only as a
  `secretKeyRef` the kubelet resolves.
- **The catalog must be readable, and must carry the controller's own keys.** Composition refuses
  with `CatalogUnavailable` when the Secret cannot be read at all (absent, or the API read fails) or
  when it omits one of the four keys the controller itself composes — `github-rw` plus the three
  kubeconfig keys (`REQUIRED_CATALOG_KEYS`). All four are required regardless of what a given env
  projects: they are what the deployment needs from ESO, not a per-env requirement. A Secret that
  reads fine with no keys is the *missing-key* case, not the unreadable one, and an unreadable catalog
  is never treated as an empty one — [admission.md](../lifecycle/admission.md).

## Kubeconfig files (D085)

Kubernetes access is granted to an env as projected kubeconfig **files**, not env vars. The base
`config` is projected for an env composed against the catalog; the two write files
(`config-dev-write`, `config-prd-write`) are projected only when the env's effective grant for that
cluster is on. Each is a Secret volume selecting exactly its catalog key, subPath-mounted as a single
file under `~/.kube`.

Every one of them is filtered against the composition's own catalog-name set, and a key that set does
not offer is not projected. For a live composition that changes nothing — the resolved set always
carries `REQUIRED_CATALOG_KEYS`, a catalog short one refusing instead of answering — but it is what
makes a [recovery](../lifecycle/recovery-mode.md) pod composable: these volumes are not `optional`, so
a floor composed against an empty set has to mount none of them rather than wedge on a Secret that may
not be there.

`~/.kube` is itself a per-pod `emptyDir` mounted ahead of those three, so the directory the pod sees
holds **exactly** what was projected: an ungranted cluster's file is absent, not present-and-empty
([home-and-overlays.md](home-and-overlays.md#kube-is-fresh-every-start-so-the-kubeconfigs-land-in-a-clean-dir)).

The **effective grant** is resolved once, in `_effective_grants`: the manifest's per-cluster
capability is a `bool | None` tri-state, so an explicit `true` or `false` wins and an unset key
resolves to the controller-global default ([config-model.md](../config/config-model.md)) rather than
to `false`. That single resolution drives **both** which write file is projected **and** the
present-flags handed to the worker in `env.json`, so the worker can never list a kubeconfig the pod
did not mount. The volume list and the mount list iterate the same projection set, so a volume always
has its matching subPath mount and the reverse.

Because the grant lands as a mount, **the projected set is a restart-fingerprint member**
(`kube_access`, [sync.md](../lifecycle/sync.md)): flipping `kubeDevWrite`/`kubePrdWrite` makes the
next sync report that a restart is needed, and the restart applies the projection and the `env.json`
present-flags together. The member reads the three projection volume **names**, and it compares the
already-resolved effective grant — a grant inherited from the controller default and one forced on
by the manifest reduce to the same value.

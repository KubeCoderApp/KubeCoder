# Secrets & kubeconfig projection

The controller never copies a catalog value (D031). Where the Secrets come from is
[secrets.md](../../../docs/conventions/secrets.md); this doc is what `PodComposer` projects into an env
pod, and how the catalog behind it is read. How a value that has changed reaches a running env is
[secret-checksums.md](secret-checksums.md).

## Secrets by reference

- **The per-env control Secret** (`{env-id}-control`) is the one Secret the controller materialises
  per env (D018). It holds the worker control token (`controlToken`) and the surface-① self-action
  token (`selfActionToken`) under distinct keys, and the pod picks each up by `secretKeyRef` as
  `KUBECODER_CONTROL_TOKEN` / `KUBECODER_ENV_TOKEN`. Its third key, `checksumKey`, is the controller's
  own, and no container references it
  ([secret-checksums.md](secret-checksums.md#the-checksum-gives-nothing-away)).
- **A bring-up reads all three back before composing**, in one read, and mints each only when the
  Secret or the key is **absent**, so a re-drive re-applies the same values (D128,
  [provisioning.md](../lifecycle/provisioning.md)).
- **One read path, two postures.** Every read of the control Secret goes through `_read_control_data`,
  which answers no data for an absent Secret — `get_secret` draws that line at the apiserver, `None`
  on a 404 and a re-raise otherwise — and raises `ControlSecretUnreadable` when the read itself
  failed; `_decode_token` raises the same for a stored token that will not decode. The checksum key
  is handed on in its stored form, so it has no decode to fail. The entry points differ only in what
  they do with the failure.
  - **`read_control_secret_or_raise` lets it through**, and the mint gate is why. Only an absence
    mints, so collapsing a failed read into `None` would mint a fresh token over a stored one the
    controller could not read — and a pod the same pass keeps (an `AlreadyExists` no-op) holds the
    value it resolved at container start, so every later controller→worker call `401`s until it
    restarts, silently. The raise fails the bring-up attempt instead: the Secret is left
    byte-identical, the pod untouched, and the env derives `error` with the curated bring-up prose.
    The boot pass's comparison of secrets reads the checksum key here too, and leaves the env up when
    the read fails.
  - **The two token readers catch it back to `None`** (`read_control_token` /
    `read_self_action_token`): the surface-① self-action guard `401`s, the tunnel, session and
    project proxies answer `502 worker-unreachable` — an unreadable token is a worker the controller
    cannot reach — and the best-effort rename and notification pushes skip. A Kubernetes read failure
    never surfaces as a `500` on any of them.
- **`GH_TOKEN`** (by the manifest's github level, catalog key `github-rw`) and the manifest's **named
  secrets** are projected onto the **dev container** as env vars by `secretKeyRef` from the
  **catalog Secret** named by `catalog_secret_name`. To add a secret, add it to the catalog and name it
  in the manifest — or, for one every environment gets, in the deployment-wide
  `controllerConfig.secrets` map, projected the same way onto **every** env's dev container, a name
  the manifest declares itself excepted ([pod-env.md](pod-env.md#deployment-wide-catalog-secrets-d275),
  D275).
- **A catalog service entry's own `secrets` map** is projected the same way, by the same
  `_catalog_ref`, onto **that service's sidecar** ([catalogs.md](../config/catalogs.md), D196). It is
  the deployment's declaration rather than the repo's, so it is not gated on the environment's
  `capabilities` the way `GH_TOKEN` is. A key the live catalog lacks refuses every environment
  selecting that service rather than starting its sidecar a variable short
  ([manifest-guards.md](../lifecycle/manifest-guards.md)).
- **Values by reference; composition reads the keys.** `SecretCatalog` uses the catalog Secret's **key
  set** — and only its keys — once per composition, with no cache: the admissible secret names *are*
  those keys, resolved live, which is why a manifest can name a key the moment the Secret holds it
  with no config change, and why a cache would make the delay between an update and admission
  unpredictable. A catalog **value** reaches the pod only by reference — a `secretKeyRef` or a Secret
  volume the kubelet resolves. The controller reads one to make its checksum, and for nothing else
  ([secret-checksums.md](secret-checksums.md)).
- **The catalog must be readable, and must carry the keys the deployment declares for itself.**
  Composition refuses with `CatalogUnavailable` when the Secret cannot be read at all (absent, or the
  API read fails) or when it omits a catalog key the deployment names itself — a `kubeconfigs`
  entry's, or a value of the deployment-wide `secrets` map (`required_catalog_keys`, derived from
  those two rather than re-listed). All of them are required regardless of what a given env
  projects: they are what the deployment needs of its catalog, not a per-env requirement — and a
  deployment declaring neither requires no key here at all.
  `github-rw` is deliberately not among them: it is required of the environment that *asks* for
  `github: rw`, refused per name like a manifest's own `secrets`
  ([secrets.md](../../../docs/conventions/secrets.md) D176,
  [manifest-guards.md](../lifecycle/manifest-guards.md)). A Secret that reads fine with no keys
  is the *missing-key* case, not the unreadable one, and an unreadable catalog is never treated as an
  empty one — [admission.md](../lifecycle/admission.md).

## Secret files (D279)

A manifest's `secretFiles` lists catalog keys the environment receives as **files** rather than
variables, each at `/run/secrets/<key>` holding the catalog value. It serves a consumer that wants a
path, such as a password file, which a variable reaches only through a setup step writing it to
disk, where the plaintext then outlives the pod on the env's durable storage.

- **One Secret volume, `secret-files`**, over the catalog Secret, its `items` selecting exactly the
  listed keys, each at a path equal to its key, `defaultMode` `0440`. Like the kubeconfig volumes it
  is not `optional`: `validate_catalog_names` has already refused a key the catalog does not hold
  ([manifest-guards.md](../lifecycle/manifest-guards.md)), and the recovery floor lists none.
- **Mounted whole and read-only at `/run/secrets`** by `_secret_files_mounts`, which only
  `_dev_mounts` and `_sidecar_parity_mounts` call: the dev container and every tool sidecar of both
  authoring forms carry it, and no catalog service sidecar, samba, image builder, policy-render or
  home-seed does.
  The tool sidecars carry it because the consumer is as often a tool run through `cexec` as the dev
  container itself ([sidecars.md](sidecars.md#tool-container-parity-d117)).
- **Whole, where the kubeconfig files are `subPath`.** The kubelet refreshes a whole Secret volume
  in place, so a changed catalog value reaches a running pod with no restart; and a Secret volume is
  tmpfs, so no key reaches node disk. The *list* is part of the mount set, so adding or removing a
  key takes a [restart](../lifecycle/restart.md).
- **Root-owned, group the pod's `fsGroup`, mode `0440`.** The kubelet writes the files as root and
  gives their group to `fsGroup`, the env uid
  ([pod-composition.md](pod-composition.md#every-container-runs-as-the-configured-home-uid-d056)).
  The group bit is what lets the non-root env user read them; an owner-only mode would lock it out.
- **A key is a file or the manifest's own variable, never both.** `Manifest` refuses at parse a
  `secretFiles` key that is also a `secrets` **value** — compared by value, so a variable merely
  *named* like the key is no conflict — and a duplicate key
  ([manifest-validation.md](../../../packages/kubecoder-contracts/docs/manifest-validation.md)). The
  rule binds the manifest's own `secrets` only: the deployment-wide `controllerConfig.secrets` and
  the `github` level's `GH_TOKEN` still project their variables for a key the manifest also lists
  here, and a catalog service's own `secrets` stay its sidecar's.
- **The worker is told nothing.** The env ConfigMap composes byte-identical with or without the
  list, so neither `env.json`, the preamble nor `kc env describe` names the files; the manifest's
  own `env` is how a consumer learns the path.
- **`/run/secrets` is free only because the ServiceAccount-token automount is off**
  ([mounts.md](mounts.md#no-container-holds-a-kubernetes-credential-d136)): on an image linking
  `/var/run` to `/run`, the kubelet's `/var/run/secrets/kubernetes.io/serviceaccount` mount would
  land beneath it.

## Kubeconfig files (D085)

Kubernetes access is granted to an env as projected kubeconfig **files** under `~/.kube`, never as
env vars. Which files exist, what they are called and what they grant is the **deployment's**
declaration — `controllerConfig.kubeconfigs`, a list with one entry per file:

- **`file`** — the bare name it lands as under `~/.kube`;
- **`catalogKey`** — the secret-catalog key holding it, and the pod volume name it becomes verbatim,
  so it must be a DNS-1123 label of at most 63 characters;
- **`description`** — the deployment's own words about what the file grants, passed to the worker
  verbatim and rendered into the env's CLAUDE.md ([env-configmap.md](env-configmap.md));
- **`grant`** — optional `{name, default}`: the `capabilities.<name>` key an env's manifest opts in
  or out of, and what an env that says nothing gets. The name may not be one the manifest's
  `capabilities` declares as a field of its own (`github`, `fleetAdmin` and `capacityExempt`) — a
  manifest writing that key sets the field, so no env could ever override the grant.

The controller names no file, no catalog key and no cluster of its own (D217,
[toolchain-scope.md](../../../docs/conventions/toolchain-scope.md)), and the list defaults to
**empty**: a deployment declaring nothing projects no file, requires no kubeconfig catalog key and
tells the worker about none. The list is validated at config load, where a bad declaration is the
deployment's own to fix ([config-model.md](../config/config-model.md)).

Each projected entry becomes a Secret volume — named after its `catalogKey`, selecting exactly that
key — subPath-mounted as a single file at `~/.kube/<file>` ([mounts.md](mounts.md)).

The **effective grant** is a two-level resolution: an entry carrying no `grant` is projected for
every env; an entry behind a named grant takes the env's own `capabilities.<name>` where the manifest
authored that key — an explicit `false` counts, and beats a `default: true` — and that grant's
`default` where it did not. Grant names are the deployment's, so a manifest naming one it does not
declare is refused rather than ignored ([manifest-guards.md](../lifecycle/manifest-guards.md)).

Every projection is additionally filtered against the composition's own catalog-name set, and a key
that set does not offer is not projected. For a live composition that changes nothing — the resolved
set always carries every configured entry's key, a catalog short one refusing instead of answering —
but it is what makes a [recovery](../lifecycle/recovery-mode.md) pod composable: these volumes are not
`optional`, so a floor composed against an empty set has to mount none of them rather than wedge on a
Secret that may not be there.

`~/.kube` is itself a per-pod `emptyDir` mounted ahead of the file projections, so the directory the
pod sees holds **exactly** what was projected: an ungranted file is absent, not present-and-empty
([home-and-overlays.md](home-and-overlays.md#kube-is-fresh-every-start-so-the-kubeconfigs-land-in-a-clean-dir)).

The whole set is resolved **once per compose**, in `_kubeconfig_projections`, and that one list is
handed to the volume builder, to every mount builder and to the worker input alike. So a volume
always has its matching subPath mount and the reverse, and `env.json`'s `kubeconfigs` entries are the
files the pod carries rather than a second derivation that could disagree with them
([env-configmap.md](env-configmap.md)).

Because a grant lands as a mount, a running pod cannot take a changed one on: flipping a
`capabilities` grant reaches an environment through a [restart](../lifecycle/restart.md), which
applies the projection and the worker's list together. A changed **value** needs a new pod as well — a
`subPath` mount is bind-mounted once at pod start and the kubelet never refreshes it — and the
controller sees to that one itself, at its next start ([secret-checksums.md](secret-checksums.md)).

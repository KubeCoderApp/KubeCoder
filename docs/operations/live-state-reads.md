# Reading live state — and what each read actually proves

Two controller-side reads carry most live verification: the env's durable tree on ZFS, and the
controller's own read paths. Both are non-disruptive, and both prove less than they look like they
prove. Reaching the instance is [live-verification.md](live-verification.md).

## The env's durable state, through the controller's `/zfs` mount

The controller pod mounts the env-storage share read-write at `/zfs`, so `exec` into it to inspect
what a change wrote:

```bash
cexec iac kubectl -n kubecoder-prd exec deploy/kubecoder-controller -c kubecoder-controller -- ls -la /zfs/<slug>/envs/<hex>
```

The tree splits an env-id's two halves apart: env `pvginkel-kubecodertestrepo-fce3cc` lives at
`/zfs/pvginkel-kubecodertestrepo/envs/fce3cc/`, and the leaf directory is the **hex alone**, not the
env-id. Under the project slug:

- `envs/<hex>/metadata.json` — the env record.
- `envs/<hex>/work/` — the checkout, mounted at `/work`.
- `envs/<hex>/home/<dir>` — one directory per per-env persistent home overlay (D096).
- `envs/<hex>/sidecars/<service>` — each catalog service's persistent data, under its catalog key.
- `envs/<hex>/state/` — the worker's private per-env state (D099), mounted into the dev container at
  `/var/lib/kubecoder-worker`; the controller provisions and chowns it, writes nothing into it, and
  reads one thing out of it — the session registry `runtime-state.json`, and only for an env whose
  worker cannot answer.
- `repos/<repo-slug>/` — a **sibling of `envs/`**, holding the env-*shared* clones (D122).

System state lives beside the project directories, under `/zfs/system/`: the single shared home
`home/` (mounted `/home/ubuntu` on every env pod, D061), the repo MRU `recents.json`, the fleet
stream's per-client positions `notification-cursors.json`, the minted surface-① credentials
`client-credentials.json` — names and one-way digests, never a credential — and every project's
timers with their run records, `timers.json`. Full semantics:
[storage-and-metadata.md](../../controller/docs/state/storage-and-metadata.md).

This is how you confirm an overlay was created or deduped, a sidecar data directory was made, or a
lifecycle op wrote what it should have. Two facts make it the check for lifecycle work: **`reset`
clears every child of `envs/<hex>/` but `metadata.json`** — so the overlays and sidecar folders you
see afterwards are the ones the re-read manifest asked for, freshly empty — and **`delete` removes
only `envs/<hex>/`**. A shared clone under `repos/` survives both, and deleting a project's last env
leaves an empty slug directory behind.

## `/readyz` proves the k8s client; `GET /environments` does not

A change to the controller's Kubernetes client seam (timeouts, retry, read plumbing) can be proven
with **zero** env disruption: `GET /readyz` runs `k8s.ping()` — a `list_namespaced_pod(limit=1)`
carrying the shared `_request_timeout` — against the real API server, so a steady stream of `200 OK`
proves the timed imperative read path.

`GET /environments` does **not** exercise that seam. It serves from `metadata.json` on disk plus the
watch threads' in-memory `LiveCache` and takes no API call of its own
([reconcile-from-cluster.md](../../controller/docs/state/reconcile-from-cluster.md)); `list_pods` /
`list_services` run only on the watch resync, and `get_*` only on lifecycle and compose paths. So it
can keep returning a full, correct-looking read model while the API server is unreachable. Use it to
prove the **read model**, never the client.

Confirm no collateral either way: the controller pod's `restartCount` stays `0`, and its log carries
no `forbidden` / `stale` / `watchdog` / `Traceback` lines.

# Provisioning (bring-up)

Bring-up is the shared `_bring_up` that create, start, and reset all run
(`environment_service.py`). It turns an `owner/Name` reference into applied Kubernetes objects, in a
fixed order, on a worker thread. The error handling is in [operations.md](operations.md); this doc is
the internals.

## The controller clones (D045)

The **controller**, not the worker, clones every repo onto the env's ZFS folder before composing the
pod (`gitclient.py`): the primary repo into `<work>/<RepoName>`, each manifest-declared extra into
`<work>/<path>`. Key properties:

- it is a **full** working clone (never shallow) — this checkout *is* the durable environment and real
  git work happens in it;
- it clones with the controller's read-only GitHub token, then resets the remote to the clean
  token-less URL, so **no credential is ever written to ZFS** (the worker wires push/pull auth at
  runtime from the per-env github level — see [secrets](../kubernetes/secrets-and-kubeconfig.md));
- a **present checkout is never pulled, fetched, or reset** on any path — create, start, or sync alike
  (D045/D090). The ZFS folder may hold in-flight work, so the controller only ever clones what is
  **missing**. (The sync path's clone-if-absent is [sync.md](sync.md).)

## Manifest, redirect, default

The manifest (`.kubecoder/config.yaml`, D038) is read fresh from the checkout (`manifest_reader.py`).
When it is **absent**, the controller drops a default one in (D060) so any whitelisted repo onboards
without a hand-authored manifest — a missing config is never an error. A present-but-malformed config
is recorded as a `validation_error`. On a **fresh** clone only, a default branch carrying just a
redirection (`ref: <branch>`) is followed — switch to that branch and re-read the real manifest (D064)
— so the real config can live off the default branch; a re-bring-up leaves the operator's checkout
alone. An absent `cwd` defaults to the repo's own directory name.

Whitelisting + slug derivation is D027 (create by GitHub reference only; the env-id slug is derived
from `owner/Name` — see [reconcile-from-cluster](../state/reconcile-from-cluster.md)); the earlier
read-via-GitHub / shallow-peek approaches (D005/D032) are superseded by this clone model.

## Compose and apply

After the clones, the controller chowns the work tree to the home uid (it ran as root), mints a fresh
control token, composes the per-env objects ([pod-composition.md](../kubernetes/pod-composition.md)),
and applies them in dependency order: ConfigMap → Secret → the exec RBAC trio (SA → Role → RoleBinding,
which the pod references by name) → the Service (reconciled in place, preserving the LB IP) → the Pod →
the HTTPS-offload front Services. All applies are idempotent so a Retry re-drives cleanly (see
[imperative-client.md](../kubernetes/imperative-client.md)). Teardown deletes the same objects in
reverse, releasing the LB IP, then `rm -rf`s the env folder (the shared home untouched).

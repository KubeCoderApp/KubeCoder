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
  runtime from the per-env github level — see [secrets](../kubernetes/secrets-and-kubeconfig.md)).
  The token is embedded into the clone URL **only when the host is github.com** (D135) — the one
  host it is a valid credential for; the primary repo URL is always github.com, so this only bears
  on manifest extra-repo URLs. Any other `https://` URL is cloned **token-less**, so a private
  non-github repo simply fails to clone, which is the correct outcome (the token was never a valid
  credential for another host — there is no fallback to add);
- a **present checkout is never pulled, fetched, or reset** on any path — create, start, or sync alike
  (D045/D090). The ZFS folder may hold in-flight work, so the controller only ever clones what is
  **missing**. (The sync path's clone-if-absent is [sync.md](sync.md).)

### `repos[].path` is optional — the git-clone default (D160)

An extra repo's `path` **may be omitted**, and then defaults to the folder `git clone <url>` would
create: the url's **last path segment**, trailing `/` ignored and a `.git` suffix stripped, **case
preserved** (`https://github.com/pvginkel/Lib.git` → `Lib`, never `lib`). A url whose last segment is
not a usable folder name — empty, `.`, or `..` — is **underivable**: with `path` omitted that is a
parse-time manifest `validation_error` naming the url, never a clone that escapes the env tree.

The default is materialized **at parse, inside the contracts model** (`ExtraRepo`), before any
validation runs. Two consequences worth knowing:

- **The controller never sees an absent path.** `path` on the *parsed* `Manifest` is always a
  resolved, non-optional `str`, so every consumer of it — the clone destination above, `repoDirs`,
  the shared-repo mounts and annotation, sync results, the restart fingerprint, dead-weight
  bookkeeping — is written against a plain string and needs no default-handling of its own. The
  sentence above ("each manifest-declared extra into `<work>/<path>`") stays exactly true.
- **Derive, then validate.** Because the fill happens before validation, any rule later added to
  `path` sees the **effective** (derived-or-explicit) value, not an absent one.

The derivation is **its own rule**, deliberately not either neighbouring parser: `gitclient.repo_slug`
lowercases and DNS-slugifies to `owner-name` for the shared clone-pool dedup (D122), and
`gitclient.parse_github_repo` is GitHub-HTTPS-only by design — founding the default on it would narrow
which urls an ordinary (non-shared) extra repo may declare.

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

After the clones, the controller chowns the work tree to the home uid (it ran as root), resolves the
env's control + self-action tokens, composes the per-env objects
([pod-composition.md](../kubernetes/pod-composition.md)), and applies them in dependency order:
ConfigMap → Secret → the exec RBAC trio (SA → Role → RoleBinding, which the pod references by name) →
the Service (reconciled in place, preserving the LB IP) → the Pod → the HTTPS-offload front Services.
All applies are idempotent so a Retry re-drives cleanly (see
[imperative-client.md](../kubernetes/imperative-client.md)). The apply block runs holding the env's
lifecycle-gate job slot and only while the bring-up's captured generation is still current — see
[gate.md](gate.md).

**Token-stable re-drive (D128).** The two per-env credentials are **reused**, not rotated: the bring-up
reads the current control token (via the shared `read_control_token` reader) and self-action token back
from the `{env-id}-control` Secret and reuses them, minting fresh **only** when the Secret is absent (a
first create). A re-drive therefore re-applies the *same* values (idempotent), so a kept pod — one the
`create_pod` AlreadyExists no-op left in place — keeps valid `secretKeyRef`s and its
controller→worker/self-action calls never 401. See
[secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md).

Teardown runs holding the same job slot, deletes the objects in reverse (releasing the LB IP), **waits
for the pod to actually be gone** before touching the folder, then removes the env folder with
`metadata.json` **last** — so an interrupted teardown always leaves either `metadata.json` (the env is
still listed `deleting` and resumed at startup) or a metadata-less remnant (the orphan sweep reaps it).
The shared home is untouched. See [recovery.md](recovery.md).

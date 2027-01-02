# Provisioning (bring-up)

The internals of `_bring_up`, the shared body create, start and reset all run
(`environment_service.py`): it turns an `owner/Name` reference into applied Kubernetes objects, in a
fixed order, on a worker thread. The operations that submit it and its error handling are
[operations.md](operations.md); the manifest checks it performs are
[manifest-guards.md](manifest-guards.md); the cancellation and mutual exclusion it runs under are
[gate.md](gate.md).

## The controller clones and reconstitutes the environment (D045)

The **controller**, not the worker, clones every repo onto the env's ZFS folder before composing the
pod (`gitclient.py`): the primary repo into `<work>/<RepoName>`, each manifest-declared extra into
`<work>/<path>`, and each `shared: true` extra once into the project pool
([shared-repos.md](../state/shared-repos.md)). The checkout *is* the durable environment, which is
what fixes the rest of the model (D045, superseding D005/D032):

- it is a **full** working clone, never shallow — real git work happens in it, and the manifest is
  read from it rather than fetched from GitHub or peeked at through a shallow clone;
- it clones with the controller's read-only GitHub token, then resets the remote to the clean
  token-less URL, so **no credential is ever written to ZFS**; the worker wires push/pull auth at
  runtime from the per-env github level ([secrets](../kubernetes/secrets-and-kubeconfig.md)). The
  token is embedded into the clone URL for **exactly one host** (D135) — the deployment's configured
  `github.cloneHost`, the one host it is a valid credential for — and the guard matches the whole
  `https://<cloneHost>/` prefix, the trailing `/` being what keeps a look-alike host
  (`<cloneHost>.evil.example`, `not<cloneHost>`) from matching it. Any other URL is cloned
  token-less, so a private repo elsewhere simply fails to clone, which is the correct outcome: the
  token was never a valid credential for it and there is no fallback to add. That host is
  **declared, not inferred**: nothing derives it from `github.apiBaseUrl`, a differently-purposed
  setting that retargets repo enumeration and, on the default deployment, does not even name the
  same host. Both keys, and what refuses a malformed one, are
  [config-model.md](../config/config-model.md). The primary repo's own URL is built on the clone
  host too, so the guard bears only on manifest extra-repo URLs;
- a **present checkout is never pulled, fetched, or reset** on any path — create, start and every
  restart alike (D045/D090), all of which are this one bring-up. The ZFS folder may hold in-flight
  work, so the controller only ever clones what is **missing**, through `GitClient.clone_if_absent`;
  a checkout dropped from the manifest stays on disk. Nothing else in the controller clones.

### `repos[].path` is optional — the git-clone default (D160)

An extra repo's `path` **may be omitted**, and then defaults to the folder `git clone <url>` would
create: the url's **last path segment**, trailing `/` ignored and a `.git` suffix stripped, **case
preserved** (`https://github.com/acme/Lib.git` → `Lib`, never `lib`). A url whose last segment is
not a usable folder name — empty, `.`, or `..` — is **underivable**: with `path` omitted that is a
parse-time manifest `validation_error` naming the url, never a clone that escapes the env tree.

The default is materialized **at parse, inside the contracts model**, before any validation runs, so
`path` on the parsed `Manifest` is always a resolved, non-optional `str`. Every consumer of it — the
clone destination above, `repoDirs`, the shared-repo mounts and annotation, dead-weight bookkeeping —
is written against a plain string and needs no default handling of its own, and any rule later added
to `path` sees the **effective** value.

The derivation is **its own rule**, deliberately neither neighbouring parser: `gitclient.repo_slug`
lowercases and DNS-slugifies to `owner-name` for the shared clone-pool dedup (D122), which would
mangle the case an ordinary checkout dir keeps, and `gitclient.parse_github_repo` accepts HTTPS on
the configured clone host alone by design, which would narrow which urls an ordinary extra repo may
declare.

## Manifest, redirect, default

The manifest is read fresh from the checkout at `.kubecoder/config.yaml` (D038, superseding D021) by
`manifest_reader.py`. When it is **absent**, the controller drops a default one in — the configured
default profile and github level, launching in the repo's own directory — so any whitelisted repo
onboards without a hand-authored manifest and a missing config is never an error (D060). A config
that is *present* and refused is not an error either — the env comes up in
[recovery mode](recovery-mode.md), on the constant floor rather than on this default manifest, and
without the file being overwritten ([manifest-guards.md](manifest-guards.md)). On a
**fresh** clone only, a default branch carrying just a redirection (`ref: <branch>`) is followed:
switch to that branch and re-read the real manifest from it (D064), so the real config can live off
the default branch. The full clone already holds every branch's objects, so the switch needs no
network and no token; restricting it to a fresh clone is what leaves a re-driven bring-up the
operator's own checkout. An absent `cwd` defaults to the repo's own directory name.

Environments are created **by GitHub reference into a whitelisted namespace only** (D027); the env-id
slug is derived from `owner/Name` (see
[reconcile-from-cluster](../state/reconcile-from-cluster.md)), and a namespace outside the whitelist
is a synchronous `403 namespace-not-whitelisted`.

## Compose and apply

`work/` is provisioned before the clone, because the clone needs a landing directory; the overlay
dirs and service subfolders are provisioned after the manifest is known, since they are derived from
it. The controller then chowns the work tree to the home uid — it cloned as root, and the pod runs as
that uid — and a chown that fails stores a warning naming the Start/Reset remedy
([issues-channel.md](../state/issues-channel.md)) rather than failing an env that would otherwise
come up Ready.

It then resolves the env's control Secret, composes the per-env objects
([pod-composition.md](../kubernetes/pod-composition.md)), and applies them in dependency order: the
Service (reconciled in place, preserving the LB IP) → ConfigMap → Secret → the Pod, stamped with the
checksums of the secrets it will start with
([secret-checksums.md](../kubernetes/secret-checksums.md)) → the HTTPS-offload front Services.
The front-Service reconcile is **unconditional**, so a port-less env that dropped its last offloaded
port still runs straggler cleanup. All applies are idempotent, so a Retry re-drives cleanly (see
[imperative-client.md](../kubernetes/imperative-client.md)).

**The Service goes first because the ConfigMap may have to hold its address.** Without a DNS suffix
the env is reached at that address alone ([env-exposure.md](../kubernetes/env-exposure.md)), and its
own file says so. So there, and only there, the bring-up polls the Service it applied for an IPv4
address (`K8sClient.wait_for_service_address`), ten seconds at most, and composes the file with the
answer. A Service that holds one from an earlier start answers on the first read. An env that is
given none in that time starts all the same: its own file then names no host until its next
bring-up, while its card follows the address as soon as there is one. The wait asks the gate at
every poll ([gate.md](gate.md)), so a Stop or a Delete ends it with no ConfigMap written.

**Token-stable re-drive (D128).** The two per-env credentials are **reused**, not rotated: the
bring-up reads the current control token and the self-action token back from the
`{env-id}-control` Secret and reuses them, minting fresh **only** when the Secret or the key is
**absent** — a first create. A re-drive therefore re-applies the *same* values, so a kept pod (one an
`AlreadyExists` no-op left in place) keeps valid `secretKeyRef`s and its controller→worker and
self-action calls never 401. The key of the env's secret checksums, in the same Secret, is reused on
the same terms, so the checksums a kept pod carries stay comparable. A read that *failed* is not an
absence: it raises out of the resolve and fails the attempt, rather than minting over a Secret the
pass could not read. It is one plain read, taken outside every gate lock. See
[secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md).

Teardown runs holding the same job slot and deletes the objects in reverse — pod, Service (releasing
the LB IP and DNS), the marker-enumerated front Services, Secret, then ConfigMap. It **waits for the
pod to actually be gone** before touching the folder, because the worker's
SIGTERM handler may still be writing into `state/`; on a timeout it raises rather than removing the
folder, leaving the env resumable. The env's tunnel reservation is reclaimed before the folder wipe,
since the wipe destroys the identity file the reclaim needs
([tunnel-reservations.md](tunnel-reservations.md)). `metadata.json` goes **last**, so an interrupted
teardown always leaves either a resumable `deleting` env or a metadata-less remnant the orphan sweep
reaps ([stuck-env.md](stuck-env.md)). The shared home is untouched.

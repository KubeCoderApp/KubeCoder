# SSH host identity (D218)

Each env's sshd presents a host key the **controller** owns end to end: it generates the key, keeps
it on the share, signs it against the deployment's step-ca where there is one, and pushes key +
certificate to the worker over surface ③. Nothing CA-related reaches the pod — no `step`, no
provisioner token, no CA url and no root certificate — so the env pod's blast radius stays what it
was. `ssh_identity.py` is the whole path; the daemon it renders the material for is [the worker's
sshd capability](../../../worker/docs/capabilities/sshd.md).

**D218 — the controller owns each env's SSH host identity.** The alternative was
split issuance: hand the pod a one-time provisioner token and let it call the CA itself. That puts a
CA credential inside every env, where the autonomous agent runs as the same uid, to save a push the
controller already has the plumbing for. One path serves first issuance, pod start, renewal and the
no-CA mode alike.

## Whose key it is (D324)

**With a `stepCa` each env has a key of its own. Without one every env shows the same key.** A client
that gets no certificate trusts the address it connected to, and a load balancer gives a deleted env's
address to a later env. With a key per env, `ssh` would then refuse that env with `Host key
verification failed.`, and a Reset would do the same at an address that stayed. With one key an address
that was trusted stays trusted. What that costs is that a host key no longer tells one env from another,
so whoever gets at one env's private key can pass for any of them.

**The configuration decides, not the CA's answer**: an env whose CA is out of reach keeps showing its
own key, the one its next certificate is for (`SshHostIdentityService._ensure_key`).

## Where it lives

- **An env's own**: `<env-dir>/ssh_host_key` (0600) and `<env-dir>/ssh_host_key-cert.pub`, beside
  `metadata.json` on the share ([storage-and-metadata.md](storage-and-metadata.md)). The certificate's
  name is exactly what `step ssh certificate --sign` writes beside the public key it signs, so one pair
  of constants names both ends.
- **The shared one**: `<zfs>/system/ssh_host_key` (0600), and no certificate.

No pod mounts either place, so a private key exists on the share and on the tmpfs of the envs that
show it, and nowhere else.

**The key and the certificate obey opposite failure rules**, and that asymmetry is the design:

- The **key** is durable state nothing can re-derive. Absence is the only thing that mints; a read
  that failed for any other reason raises rather than minting over a value that clients may already
  trust — the control Secret's rule
  ([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)). It is ed25519, and generated
  when the first env needs it. An env's own stays until a Reset or a delete clears the env's folder, so
  a pod recreate changes nothing; the shared one outlives every env, as long as the share keeps its
  files.
- The **certificate** is derived, so nothing about it is worth raising over: one that does not parse
  is re-signed, and one the share will not hand back — absent, or unreadable for a mode or ACL
  reason — reads as none in hand and is re-signed over too. A signing failure is a warning, never an
  error. Hence the certificate's read catches `OSError` where the key's catches only
  `FileNotFoundError`: there is a bare key to fall back to when no certificate can be had, and
  nothing at all when the key itself cannot be read.

The mint runs under a lock as wide as the key, so a renewal pass and a pod-start push, or two envs
that start at once, cannot both generate one: the metadata store's per-env lock for an env's own
key, and the service's own for the shared one. Signing stays **outside** it: a certificate is
interchangeable, and the lock would otherwise hold an env's metadata for the length of a CA call.

## Signing

`StepCaClient` shells out to `step ssh certificate --host --sign` against
`controllerConfig.sshd.stepCa` ([config-model.md](../config/config-model.md)). Its runner is
injectable for `gitclient`'s reason — the CI image carries no `step`, so a CA client that is not
injectable could not be unit-tested here at all.

- **`--root` comes from the deployment (D247).** `step` has no system-trust fallback, so the CA has
  to be named by path — and the path is `KUBECODER_STEP_CA_ROOT`
  ([settings.md](../config/settings.md)), naming a file the deployment mounts into the controller
  pod. No certificate is baked into the image, so rotating the root is a deployment change and never
  a controller release. **A configured `stepCa` requires it**: `assert_sshd_config` refuses startup
  unless the variable is non-blank and names a readable file, so every signing call carries a
  `--root`. That is what makes a wrongly mounted ConfigMap — or a chart value that rendered the
  variable empty, which is byte-identical to an unset one — a refused deploy rather than a fleet
  quietly running on uncertified host keys.
- **The provisioner password is never on disk.** It arrives as
  `KUBECODER_STEP_CA_PROVISIONER_PASSWORD` ([settings.md](../config/settings.md)) and is written
  into a per-call scratch dir under the **controller's own** `/run/kubecoder`
  ([the controller pod's volume set](../../../docs/platform/controller-pod-containers.md#the-pods-volume-set)),
  which a `finally` removes on every path, signed or not.
- **168h of validity, re-signed under 48h remain.** The certificate carries the env's DNS name —
  the env-id joined to the deployment's DNS suffix
  ([env-exposure.md](../kubernetes/env-exposure.md)) — and its bare id as principals, and its key id
  is that DNS name. So a `stepCa` without a suffix refuses startup too.
- **This client's only call is SSH host-certificate signing, never an X.509 leaf.** A step-ca
  configured by a file-based `ca.json` loads no per-provisioner policy from it, so that scope is a
  property of this code or of nothing.

No `stepCa` block configured is a supported mode, not a degradation: `build_step_ca_client` returns
`None`, every env gets the shared bare key, and clients TOFU once per address.

## Two triggers, one path

**Pod start** is the notification subscriber's `/status` re-pull: after it seeds the worker-status
cache it calls `ensure_pushed`, which acts **only** on a worker reporting `awaiting-identity`
([notifications.md](../surfaces/notifications.md)). So a pod that comes up without a key is reachable
within a poke rather than within a tick, and a poke about anything else costs no CA call.

**Renewal** is `SshHostIdentityLoop`, a 60s tick over `run_pass`. The pass walks the worker-status
cache's env ids — that cache *is* the running-and-reachable set, seeded by the subscriber and
evicted on every exit from it, so the pass structurally skips a stopped or unreachable env with no
status check of its own.

`run_pass` acts on `awaiting-identity` and `running` and skips everything else. `starting` and
`failed` already hold an identity and report `certificateNotAfter` as null whatever is on their
volume — the worker fills that field only in `running` — so a push decided from there would fire on
every tick of a restart backoff and re-exec the daemon each time. For a `running` worker the pass
compares the certificate's expiry against the reported `certificateNotAfter` and pushes only on a
mismatch, which is what makes a steady-state tick free.

## The push, and what a failure costs

`PUT /capabilities/sshd/host-identity` carries the **whole** identity every time — no partial update
and no read-back, so a certificate that arrives after the key is a second full push
([worker-client.md](../surfaces/worker-client.md)). It is sent without `exclude_none`: a null
`certificate` is the "no certificate in play" signal the worker acts on, not an omission.

Every failure on this path is contained and retried on the next tick, because **availability is the
point of the transport and the certificate is an upgrade on top**:

| Failure | What happens |
| --- | --- |
| **anything on the signing path** — the CA unreachable or refusing, `step` missing or unexecutable, the scratch dir unwritable, the signed certificate unwritable to the share | whatever is in hand goes out — a still-valid certificate, or none at all, in which case the env's sshd runs on a bare key |
| the key cannot be read or minted | the env is skipped for this pass and logged; there is no fallback for this one |
| no pod IP, or the control Secret is unreadable | the push is skipped |
| the PUT itself fails | logged at warning; the identity on the share is unchanged |

The signing row is deliberately wide — one `except (StepCaError, OSError)` spanning the CA call and
the write that persists its result — because the alternative is not a degraded transport but no
transport: an exception escaping the pass skips the env whole, key included, and leaves its sshd in
`awaiting-identity` with nothing to serve. It stops short of a blanket `except Exception`, because
the row below it is exactly the failure that must still propagate.

None of these blocks the env, gates readiness, or moves its status. What the operator sees is a
[warning on the env's issue channel](issues-channel.md) — one shape while no certificate is in hand,
another once the one the env still holds runs down to its last day, which is what a signing path
failing for longer than the renewal window comes to.

## Where the loop sits

`SshHostIdentityLoop` is an **`asyncio` task**, not one of the daemon threads the other periodic
subsystems run on — the notification subscribers' reason: its pass ends in a call on the shared
async worker client. It starts after the subscribers (its pass walks the cache only they fill) and
is stopped ahead of them, because an in-flight pass holds the client the teardown goes on to close
([startup-and-daemons.md](../architecture/startup-and-daemons.md)). Everything blocking inside it —
the share, the `step` subprocess — hops off the loop through `anyio.to_thread.run_sync`.

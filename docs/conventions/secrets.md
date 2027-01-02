# Secrets

KubeCoder reads its Kubernetes Secrets **by name** and gets them from whoever deploys it. A secret
reaches a pod **by reference** — the pod spec names the Secret and the key, and the kubelet resolves it
(D031). No value is copied into a pod spec, and of a secret an environment holds the controller keeps
only a checksum
([below](#a-changed-value-reaches-a-running-environment-at-the-controllers-next-start-d312)).

The rule for adding one: **put it in the catalog Secret, then name it** — in the repo manifest's
`secrets:`, as a dev-container variable, or its `secretFiles:`, as a file on the dev container and
every tool sidecar
([secrets-and-kubeconfig.md](../../controller/docs/kubernetes/secrets-and-kubeconfig.md#secret-files-d279)),
or in a `controllerConfig.services` entry's `secrets:`, for that service's sidecar
([catalogs.md](../../controller/docs/config/catalogs.md)). Never bake one into an image or a config
file. There is no controller-side list to update alongside it and no redeploy — the key becomes
admissible as soon as the Secret holds it.

## What makes the Secrets is the deployment's

The chart makes none of them and ships no template for one. It has a **name** for each, which a
deployment may change: the map `secrets` in its values, and `controllerConfig.samba.credentialSecret`.
What fills a Secret of that name is no concern of KubeCoder's. The install page makes each with
`kubectl`, and a deployment with a secret store has an operator such as External Secrets write them. A
pod whose Secret isn't there does not start, and its events name the Secret.

Two shapes of Secret:

- **The catalog**, `kubecoder-secret-catalog` by default: the bounded key-set the controller admits and
  projects into env pods. **No secret of the control plane may stand in it**, since each of its keys is
  a name that any repository's own file may ask for. It has to exist even where no repository asks for
  anything ([below](#who-declares-a-key-decides-how-it-fails-d176)).
- **The control plane's own**, one Secret each. They hold their value under the key `token`: the bot's
  Telegram token, the two clients' credentials, the bearer of the MCP adapter, and the GitHub token the
  controller clones with (`KUBECODER_GITHUB_TOKEN`). Two differ. The Samba share's password is under
  `PASSWORD`, and that is the Secret's **only** key, since the sidecar gets the whole Secret as its
  environment. The password of step-ca's provisioner is under `password`, and only a configured
  `sshd.stepCa` reads it, as `KUBECODER_STEP_CA_PROVISIONER_PASSWORD`. The CA root certificate the
  controller needs beside it is no secret: the chart takes it as plain text
  ([controller-pod-containers.md](../platform/controller-pod-containers.md#the-pods-volume-set)).

**A surface-① client is registered by a variable**, `KUBECODER_CLIENT_TOKEN_<NAME>` on the controller's
Deployment, which holds that client's credential
([auth.md](../../controller/docs/architecture/auth.md)). The chart sets the bot's and the MCP adapter's,
each from a Secret of its own that the client's Deployment reads too. So replacing one client's
credential touches no other's. Every other named client's credential is **minted by the controller** and
is in no Secret at all
([client-credentials.md](../../controller/docs/architecture/client-credentials.md)).

**The catalog's contents are deliberately not enumerated** — not here, not in the chart. A second
listing would have nothing left to be checked against, so it could only drift. To see what the
catalog holds, read the Secret's keys.

## A made-up secret in a test stops a push too

Each push of this repository is read for secrets before it goes out, every commit of it with its message
([slice-test-plan.md](../operations/slice-test-plan.md)). The scan can't tell an invented key from a real
one and makes no exception for a test or a sample. So a test that needs a key or a token **makes it as it
runs**, and a page or a commit message quotes none. A hit is taken out of the commit that has it: one that
a later commit removes is still published.

## The controller has no identity at a secret store

It reads Kubernetes Secrets and nothing behind them. Composition reads the catalog's **key set and
nothing else**, live, one cluster read per composition with no cache — the admissible names *are* those
keys, which is why a manifest can name a key the moment the Secret holds it, and why caching would make
the delay between an update of the Secret and admission unpredictable.

So adding, seeding and rotating entries is the operator's, never the controller's. What the controller
generates itself never goes near this plane: the per-env tokens and checksum key in the one Secret it
creates per environment
([secrets-and-kubeconfig.md](../../controller/docs/kubernetes/secrets-and-kubeconfig.md)), and on the
share, in no Secret at all, the minted surface-① client credentials, which are kept hashed
([client-credentials.md](../../controller/docs/architecture/client-credentials.md)), the SSH host keys
([ssh-host-identity.md](../../controller/docs/state/ssh-host-identity.md)) and the key of KubeCoder's own CA
([certificate-authority.md](../../controller/docs/state/certificate-authority.md)).

## A changed value reaches a running environment at the controller's next start (D312)

A variable, a kubeconfig and the samba credential reach a container only as it starts, so a new value
in a Secret changes nothing in a pod that is up. The controller closes that gap when it starts: it
restarts the running environments that hold a value which has changed, and leaves the others up. To
tell, it reads the values each environment's pod references and compares checksums of them, the only
use it makes of one
([secret-checksums.md](../../controller/docs/kubernetes/secret-checksums.md)).

So whoever rotates a secret that environments hold restarts the controller once the Secret has the new
value:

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

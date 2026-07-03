# Secrets

KubeCoder never hand-rolls Kubernetes Secrets. Every secret is backed by the **External Secrets
Operator** (ESO), which materialises a curated catalog from OpenBao into a single namespace Secret;
env pods receive only the entries they declare, projected as named environment variables (D031).

## How it works

- A fixed, rarely-changing **catalog** of keys is defined once and materialised by ESO into one
  namespace Secret. This is exactly the bounded-key-set job ESO is built for.
- An env's manifest names the catalog entries it needs; the controller projects each as an
  environment variable by `secretKeyRef` from that Secret. The mapping is direct catalog → env-var —
  there is no glue layer that copies or reshapes secrets.
- Each per-env pod also gets a small per-env **Secret** holding only its control token (the south
  surface ③ bearer); see [wire-surfaces.md](../architecture/wire-surfaces.md).

## The trust consequence

The **controller has no OpenBao identity of its own**. It does not read OpenBao; it only references
the ESO-materialised catalog. This keeps the brain out of the secret store entirely — minting,
rotating, and adding catalog entries are operator/ESO actions, not controller actions.

The rule for anyone adding a secret: **add it to the ESO catalog, then project it by name** in the
manifest. Never create a Secret directly, never bake a secret into an image or config file.

## The catalog contents

The catalog lives in OpenBao under `kv/eso/prd/kubecoder/prd/*` (mount `kv`, v2): `api-token`,
`bot-token`, `callback-secret`, `github-token` (the controller's clone token, field `token`), and
`catalog` (holding `github-rw` and `openai-api-key`). ESO materialises these into the namespace
Secret; the projected k8s Secret for the clone token is `kubecoder-github-token`.

**All GitHub tokens are classic PATs** (`ghp_…`) owned by the `pvginkel` user — not fine-grained.
Because cloning is controller-side (D045), the controller's `github-token` reads **every** `pvginkel`
repo, public or private: a repo's visibility and the env's `github` capability are irrelevant to
whether the clone succeeds. Classic PATs have no per-repo scoping, so never make a test repo public to
"sidestep token scoping" — that is a fine-grained assumption that does not apply here.

# Secrets

KubeCoder never hand-rolls Kubernetes Secrets. Every secret is backed by the **External Secrets
Operator** (ESO), which materialises a curated catalog from OpenBao into a single namespace Secret;
env pods receive only the entries they declare, projected as named environment variables (D031).

## How it works

- The **catalog** of admissible keys is declared **once**, in the deployment's ESO entry, and
  materialised by ESO into one namespace Secret. There is no second list anywhere for it to drift
  against: the controller derives what it admits from that Secret (D176, below). This is exactly the
  bounded-key-set job ESO is built for.
- An env's manifest names the catalog entries it needs; the controller projects each as an
  environment variable by `secretKeyRef` from that Secret. The mapping is direct catalog → env-var —
  there is no glue layer that copies or reshapes secrets.
- Each per-env pod also gets a small per-env **Secret** holding only its control token (the south
  surface ③ bearer); see [wire-surfaces.md](../architecture/wire-surfaces.md).

## The trust consequence

The **controller has no OpenBao identity of its own**. It does not read OpenBao; it only references
the ESO-materialised catalog. It does read that Secret — but its **keys only**, to decide which
names a manifest may use. A catalog **value** is never read into the controller: the pod spec
references the catalog Secret by name and the kubelet resolves it, and nothing on the control plane
ever holds it. This
keeps the brain out of the secret store entirely — minting, rotating, and adding catalog entries are
operator/ESO actions, not controller actions.

The rule for anyone adding a secret: **add it to the ESO catalog, then project it by name** in the
manifest. Never create a Secret directly, never bake a secret into an image or config file. There is
no controller-side list to update alongside it, and no redeploy: the key is admissible as soon as
ESO has materialised it.

**The property name in the OpenBao leaf becomes the Kubernetes Secret key verbatim**, because the
catalog is extracted wholesale rather than mapped property-by-property. So the name has to be a
valid Secret key — `[-._a-zA-Z0-9]+`, per the Kubernetes API. A property carrying a space, a slash
or a colon is not merely skipped: it is a key the Secret cannot represent, and the failure is the
catalog's, not that one entry's. Name catalog properties the way you would name an environment
variable's source, and this never comes up.

## The catalog contents

The catalog is one OpenBao leaf — `kv/eso/prd/kubecoder/prd/catalog` (mount `kv`, v2) — extracted
whole into the namespace Secret. **Its contents are the operator's, and are deliberately not
enumerated here or anywhere in the chart**: an enumeration would have no second declaration left to
be checked against, so it could only drift. To see what the catalog holds, read the leaf.

Alongside it, OpenBao holds the control plane's own secrets under `kv/eso/prd/kubecoder/prd/*`, one
leaf each; the chart's ESO entries declare them and are where to read the current set. Among them is
`github-token`, the controller's clone token (field `token`, projected as the
`kubecoder-github-token` Secret).

**All GitHub tokens are classic PATs** (`ghp_…`) owned by the `pvginkel` user — not fine-grained.
Because cloning is controller-side (D045), the controller's `github-token` reads **every** `pvginkel`
repo, public or private: a repo's visibility and the env's `github` capability are irrelevant to
whether the clone succeeds. Classic PATs have no per-repo scoping, so never make a test repo public to
"sidestep token scoping" — that is a fine-grained assumption that does not apply here.

## D176 — one declaration, and who declares a key decides how it fails

The catalog is declared **once**, in the ESO leaf. The controller holds no list of admissible secret
names: it reads the materialised Secret's key set live, per bring-up attempt and per sync, and that
key set *is* what a manifest may name. The failure mode this retires is drift between two
hand-synced declarations — a key in the leaf but not the controller's list was refused admission; a
key in the list but not the leaf left the env pod Pending forever with no error.

What replaces it is a demarcation on a single axis: **who declares the key.**

- **Names a repository's manifest declares** — `profile`, a `services` entry, a `secrets` value, a
  `tools[].use` — are **best effort**. An unknown one does not fail the environment: it is resolved
  away (the default profile substituted; the service, toolchain or env var dropped), the environment
  starts, and a `warning` records what that cost. The operator's reason is diagnosis ergonomics — a
  running environment is what makes the problem fixable at all.
- **Keys the controller declares for itself** — `github-rw` and the three `kubeconfig*` files — are
  a **hard deployment requirement**. All of them are required of the catalog unconditionally, with
  no per-key special-casing and no gating on whether a given environment happens to project one. A
  missing one is a deployment fault, so composition fails. So is a catalog that cannot be read at
  all, which is deliberately never collapsed into an empty key set: that would silently strip every
  secret from every environment in the fleet on one bad read.

The axis is *who declares the key* and nothing else — not how important an individual key is, and
not which mechanism projects it. There are no exceptions on either side.

This **amends D031** rather than superseding it: ESO still materialises the catalog, the controller
still projects by reference, and it still holds no OpenBao identity. What is new is that the
declaration is singular and the admissible set is derived from it.

The controller-side mechanics — where each check sits in composition, and why — are in
[secrets-and-kubeconfig.md](../../controller/docs/kubernetes/secrets-and-kubeconfig.md) and
[admission.md](../../controller/docs/lifecycle/admission.md).

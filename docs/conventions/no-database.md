# No database — state lives in Kubernetes

KubeCoder has **no database**. The state of an environment lives entirely in the Kubernetes objects
that make it up, and the components reconstruct their view by reading the cluster (D019).

## env-id is the key

Every per-env object carries one shared label, `env-id`, whose value is `<slug>-<6 hex>` (the slug
derived from the repo, the hex for uniqueness). That single label is:

- the **primary key** in the REST API,
- the **selector** the controller uses to find all of an env's objects (pod, Service, ConfigMap,
  Secret, LB) in one query, and
- the host part of the env's `<env-id>.home` DNS name.

Because one selector recovers everything about an env, the controller needs no separate store of
truth — the cluster *is* the store.

## Who reconciles from what

- The **controller** reconciles env state from the **cluster**: it watches pods labelled `env-id`,
  reads the per-env objects, and calls the worker for in-pod detail. It never persists env state
  outside Kubernetes; per-env metadata that has no natural home on a built-in object is kept in a
  small per-env metadata file rather than a database (D046).
- The **bot** reconciles env state from the **controller** (never from the cluster directly) — on
  startup it does a full `GET /environments` to be consistent after downtime, then tracks live
  lifecycle events. Its in-memory state is disposable; losing it on restart is harmless.

The consequence to preserve: **no component is the sole memory of an env**. Anything that must
survive a restart is either a Kubernetes object or is derivable from one.

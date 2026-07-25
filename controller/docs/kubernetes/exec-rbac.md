# Per-env exec RBAC

Every env gets a per-env RBAC trio — a ServiceAccount, a Role and a RoleBinding — that lets the dev
container's `cexec` exec into a sibling tool sidecar **in its own pod, and nowhere else** (D077). It
is a deliberate, bounded exception to "the controller never execs and orchestration flows through the
API boundary": the privilege belongs to the *env pod* for in-pod tool use, and the controller never
holds it ([imperative-client.md](imperative-client.md)).

## The trio

`PodComposer` emits all three for every env, and bring-up applies them before the pod that references
the ServiceAccount by name: SA → Role → RoleBinding, deleted in reverse at teardown. The Role carries
exactly **one** rule — `create` on `pods/exec`, scoped through `resourceNames` to the env's **own**
pod name. `resourceNames` genuinely restricts the subresource here because the pod name is part of the
exec request URL. The RoleBinding binds the env's ServiceAccount to that Role.

The credential the env pod actually presents is a projected token mounted into the dev container
alone, never into a sidecar — see the SA-token projection in
[pod-composition.md](pod-composition.md).

## Why the controller can grant exec without holding it

The controller's own Role carries the RBAC verbs `escalate` and `bind` rather than `pods/exec` (D080).
Kubernetes' privilege-escalation gate would otherwise refuse to let it author a Role more powerful
than its own; `escalate` gates authoring the Role and `bind` gates the RoleBinding that references it,
and both are checked against the *referenced* role, which is why `bind` sits on `roles`. The result is
that the controller can mint and bind an exec grant it can never exercise, leaving the orchestration
boundary intact. The worker-side `cexec` mechanics are in the worker docs.

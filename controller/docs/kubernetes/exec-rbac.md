# Per-env exec RBAC

Every env gets a per-env RBAC trio — a ServiceAccount, a Role, and a RoleBinding — that lets the dev
container's `cexec` exec into a sibling tool sidecar **in its own pod, and nowhere else** (D077). It is
a deliberate, bounded exception to "the controller never execs and orchestration flows through the API
boundary": the privilege is granted to the *env pod* for in-pod tool use, not held by the controller.

## The trio

`PodComposer` emits all three (always, for every env), and bring-up applies them before the pod
(which references the SA by name): SA → Role → RoleBinding (teardown deletes them in reverse). The Role
has exactly **one** rule — `create` on `pods/exec` — scoped via `resourceNames` to the env's **own**
pod name (the pod name is in the exec request URL, so `resourceNames` genuinely restricts it). The
RoleBinding binds the env SA to that Role. The SA's token is left auto-mounted so `cexec` can read it;
the dev container learns its own pod name from the downward-API `POD_NAME`
([pod-composition.md](pod-composition.md)).

## Why the controller can grant exec without holding it

The controller holds the RBAC verbs `escalate` and `bind` (not `pods/exec` itself), which let it mint
and bind a Role granting exec without ever being able to exec into an env pod (D080) — keeping the
orchestration boundary intact. The worker-side `cexec` mechanics are in the worker docs.

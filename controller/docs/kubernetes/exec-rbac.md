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
RoleBinding binds the env SA to that Role.

SA-token **automount is off pod-wide** (`automountServiceAccountToken: false` on the pod, D136), so
the kubelet injects the token into **no** container. The in-cluster credential — token, cluster root
CA, and namespace — is instead projected into the **dev container alone**, mounted read-only at the
standard service-account path `cexec` reads, so no service, tool, toolchain, kaniko, or Samba sidecar
holds a token even though the Role above grants exec on the pod. The RBAC trio and the dev
container's downward-API `POD_NAME` discovery are unchanged; the projection shape and its rationale
are in [pod-composition.md](pod-composition.md).

## Why the controller can grant exec without holding it

The controller holds the RBAC verbs `escalate` and `bind` (not `pods/exec` itself), which let it mint
and bind a Role granting exec without ever being able to exec into an env pod (D080) — keeping the
orchestration boundary intact. The worker-side `cexec` mechanics are in the worker docs.

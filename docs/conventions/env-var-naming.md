# Env-var naming

Every environment variable KubeCoder defines for its own purposes uses one prefix, **`KUBECODER_`**
(no underscore between `KUBE` and `CODER`) — `KUBECODER_CONTROL_PORT`, `KUBECODER_ENVIRONMENT_ID`,
`KUBECODER_CONTROLLER_URL`, `KUBECODER_ENV_TOKEN`, and the rest. This is a naming **rule**, not a
list: any new KubeCoder-owned var takes the prefix (D106).

Third-party vars that carry a required upstream name are exempt by definition — they are named by the
tool that reads them, not by KubeCoder: `GH_TOKEN`, the projected catalog secrets, `VSCODE_*`, `TZ`,
`HOME`, `PATH`.

The env-id var the controller stamps on every env pod (so an in-env agent can introspect which
environment it is) is `KUBECODER_ENVIRONMENT_ID`. It was originally minted as the underscore-split
`KUBE_CODER_ENVIRONMENT_ID`; that lone outlier was renamed to the single-prefix form as a clean break
with no compatibility alias — nothing reads it programmatically (the controller only *sets* it, and
the worker documents it in the rendered `~/.claude/CLAUDE.md` for the in-env agent), so there was
nothing to keep alive. The direction (rename the one outlier rather than the ~20 conforming vars)
followed the ~20:1 majority already on `KUBECODER_`.

# Config input

How the worker learns about its environment. Everything arrives **declaratively** — the worker
fetches nothing from the controller (D002, D003). `config.Load` (`internal/config`) reads the mounted
`env.json` and overlays the pod-spec env vars the worker needs at runtime, producing one resolved
`Config`.

## The mounted contract

`env.json` (default `/etc/kubecoder/env.json`, the controller-mounted ConfigMap) decodes into a
`contracts.WorkerEnvConfig`. The decode is **strict** — `DisallowUnknownFields`, reproducing the
Pydantic `extra="forbid"` behaviour on the source models — so an unrecognised key is a hard error at
load, not a silent drop. This is the worker's half of the input contract; the controller's half is
documented in `api/worker-api.md`.

## The pod env overlay

A handful of values come from pod env rather than the ConfigMap, resolved in `Load` with documented
fallbacks: the control token (`KUBECODER_CONTROL_TOKEN`; empty means "no token configured" — every
bearer route then 401s), the control port (pod env wins over the contract default, which wins over
44555), `HOME`, the work root (`KUBECODER_WORK_ROOT`, default `/work`), `GH_TOKEN`, and the per-pod VS
Code CLI data dir (`VSCODE_CLI_DATA_DIR`). Secrets arrive only as projected env vars — the worker never
reads a secret store.

The worker's **private state dir** (where `runtime-state.json` lives) is **not** in this overlay: it is
a **fixed literal path** `/var/lib/kubecoder-worker` the controller provisions and mounts, not a
delivered env var (see [sessions/registry-and-tmux.md](sessions/registry-and-tmux.md)). The worker no
longer maintains an exported status file — `GET /status` is the single status surface.

## Derived paths

`Config` exposes the derived locations the rest of the worker uses, so the join rules live in one
place: `LaunchCwd()` (the default launch directory — see [cwd-resolution.md](cwd-resolution.md)),
`VscodeSharedDir()` / `VscodeServerDir()` (the tunnel's persisted auth and server dirs in the shared
home — see [capabilities/code-tunnel.md](capabilities/code-tunnel.md)), and `TunnelEnabled()`. The
shared home those sit under is the system-level [shared ZFS home](../../docs/platform/shared-home.md).

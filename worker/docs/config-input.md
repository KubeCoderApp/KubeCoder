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
44555), `HOME`, the work root (`KUBECODER_WORK_ROOT`, default `/work`), `GH_TOKEN`, the per-pod VS
Code CLI data dir (`VSCODE_CLI_DATA_DIR`), and the env's display name
(`KUBECODER_ENVIRONMENT_NAME`; the controller omits the var entirely when no name is set, so an
absent var means `EnvName == ""`). Secrets arrive only as projected env vars — the worker never
reads a secret store.

`EnvName` drives the per-pod runtime file `/run/kubecoder/env-name` (the field `Config.EnvNamePath`,
defaulted to the `envname.DefaultPath` const): at startup `run()` writes the file (the name plus a
trailing newline) when a name is set and removes it when unset, so the in-pod shell prompt can read
it (and fall back to the pod hostname when it is absent). The file is **cosmetic** — a write/remove
failure is non-fatal (logged, never bricks startup; D-A1) — and is kept live on a controller rename
by the surface-③ `POST /env-name` route (see [api/surface-3.md](api/surface-3.md)). The path is a
plain `Config` field rather than a fixed literal so the startup write, the route, and the `worker env
rename` propagation-wait poll read one value (and tests point it at a temp dir).

`Config.ManagedClaudeMdDir` is the sibling seam for the per-env `CLAUDE.md` render dir (Claude Code's
container-local Managed-memory path): like `EnvNamePath` it is a plain `Config` field defaulted to a
single-literal-source const (`config.DefaultManagedClaudeMdDir = "/etc/claude-code"`) that the render
reads, so it points at one value in production and a `t.TempDir()` under test (see
[setup/claude-md-template.md](setup/claude-md-template.md)). It is a container-local mount, not a
delivered env var.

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

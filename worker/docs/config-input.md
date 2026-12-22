# Config input

How the worker learns about its environment. Everything the **daemon** needs arrives declaratively:
it fetches nothing from the controller (D002, D003). `config.Load` reads the mounted `env.json` and
overlays pod env vars into one resolved `Config`.

The same `Config` also carries what the controller-facing **CLI** verbs need — a controller URL and a
self-action token — so "the worker fetches nothing" is a statement about the serve path, not about the
binary ([cli-tree.md](cli-tree.md)).

## The mounted contract

`env.json` — default `/etc/kubecoder/env.json`, overridable by `KUBECODER_ENV_JSON` — decodes into a
`contracts.WorkerEnvConfig`. A read failure is a hard error.

The decode is **strict in one direction only**. `DisallowUnknownFields` reproduces the Pydantic
`extra="forbid"` behaviour, so an unrecognised key fails the load rather than being silently dropped.
There is **no required-field enforcement**: an absent key leaves its Go zero value. Required-ness is
enforced downstream instead, as a per-command precondition — the controller-facing verbs each check
for the env id, controller URL and self-action token they need and exit 1 with a missing-precondition
message. `kc catalog` is the deliberate exception: it needs only the URL, because the endpoint is open.

## The pod env overlay

| Var | Effect |
| --- | --- |
| `KUBECODER_ENV_JSON` | the `env.json` path itself |
| `KUBECODER_CONTROL_PORT` | wins over `env.json`'s `controlPort`, which wins over 44555 |
| `HOME` | the env's home, default `/root` |
| `KUBECODER_WORK_ROOT` | the work root, default `/work` |
| `KUBECODER_CONTROL_TOKEN` | the surface-③ bearer; empty means no token configured, and every bearer route then 401s |
| `KUBECODER_ENV_TOKEN` | the **self-action token** — the bearer the controller-facing CLI verbs send; never used by the server |
| `KUBECODER_CONTROLLER_URL` | surface ① base URL for those same verbs |
| `GH_TOKEN` | the GitHub token ([setup/github-auth.md](setup/github-auth.md)) |
| `VSCODE_CLI_DATA_DIR` | the per-pod VS Code CLI data dir |
| `KUBECODER_ENVIRONMENT_NAME` | the display name; the controller **omits the var entirely** when unset, so an absent var means an empty name |

A malformed `KUBECODER_CONTROL_PORT` is a **hard `Load` error**, not a fallback — unlike every other
overlay value, which degrades to its default. A port the controller injected wrongly should be loud.

Secrets arrive only as projected env vars; the worker has no secret-store client of any kind.

Not every mode loads this config. The daemon does, and so do the policy render (`renderpolicy`) and
the five controller-facing CLI verbs.
`kc project` and the session CLI never call `Load` at all — they read the few env vars they need
directly (`KUBECODER_PROJECT_YAML`, `KUBECODER_VSCODE_WINDOW_ID`), and `setup` reads `GIT_USER_NAME`
/ `GIT_USER_EMAIL` the same way. `cexec` takes no *value* from it either — it finds its activation
channel through `KUBECODER_TOOL_ACTIVATION_JSON`, or through its `/etc/kubecoder` default where that
variable is unset, which is how it resolves a target when it runs inside a tool sidecar
([cexec-tool-activation.md](cexec-tool-activation.md)) — but it does call `Load` as a **probe** on
one path: when that channel is unreadable, whether `Load` succeeds is what tells `cexec` whether
`kc env restart` can still run, and only the error is looked at ([cexec.md](cexec.md)).
The `cexecd` exec daemon loads nothing at all: its socket path is its single argument
([exec-socket.md](exec-socket.md)). Nor do `kc sandbox-hook`, which reads its scope from
`KUBECODER_SANDBOX_SCOPE`, and the box's `sandboxinit`, whose whole job is on its command line
([sandbox.md](sandbox.md)).

One pod variable belongs to no mode's config at all. `KUBECODER_MANUAL_URL` — the operator manual's
address, which the controller stamps on the dev container and the policy-render init — is not a
`Config` field and no path passes it through `Load`; each of its renderers reads it where it
renders — the three that render the `kc` help footer ([cli-tree.md](cli-tree.md#help)) and the
per-env preamble's manual pointer ([setup/claude-md-template.md](setup/claude-md-template.md)).

## Path seams, not env vars

Four container-local paths are plain `Config` fields defaulted to single-literal consts rather than
delivered env vars, so production reads one value and tests point them at a `t.TempDir()`:

- **`EnvNamePath`** (`/run/kubecoder/env-name`) — the per-pod file the in-pod shell prompt reads. At
  startup the worker writes the name plus a newline when one is set and removes the file when it is
  not. The file is **cosmetic**: a write or remove failure is logged and never bricks startup, and it
  is not a gating setup step. The surface-③ `POST /env-name` route keeps it live across a controller
  rename, and `kc env rename` polls it to observe propagation — three readers, one field, so they
  cannot drift.
- **`ManagedClaudeMdDir`** (`/etc/claude-code`) — where the managed policy renders: the per-env
  preamble ([setup/claude-md-template.md](setup/claude-md-template.md)) and, beside it, the worker's
  Claude hook scripts, the managed settings that register them, the render's outcome and — in a
  `fleetAdmin` environment only — the north adapter's MCP registration
  ([setup/claude-launch.md](setup/claude-launch.md)).
- **`SshdDir`** (`/run/kubecoder-sshd`) — where the sshd capability renders its config,
  `authorized_keys`, host key and host certificate
  ([capabilities/sshd.md](capabilities/sshd.md)). Deliberately **not** under `/run/kubecoder`: that
  one is node-backed and mounted read-only on every parity sidecar, while this is a dev-container-only
  tmpfs, because the env's SSH host private key lives here.
- **`EditorSocket`** (`/run/kubecoder/editor.sock`) — the Unix socket the web editor listens on
  ([capabilities/editor.md](capabilities/editor.md)). Its gate's port, `EditorGatePort` (`44558`),
  is defaulted the same way, and a test sets `0` for a port of the kernel's choosing.

The worker's **private state dir** is neither: it is the fixed literal `/var/lib/kubecoder-worker`
that the controller provisions and mounts ([sessions/registry-and-tmux.md](sessions/registry-and-tmux.md)).

## Derived paths

`Config` exposes the derived locations the rest of the worker uses, so the join rules live in one
place: `LaunchCwd()` (the default launch directory, see [cwd-resolution.md](cwd-resolution.md)),
`VscodeSharedDir()` and `VscodeServerDir()` (the tunnel's persisted auth and server dirs, see
[capabilities/code-tunnel.md](capabilities/code-tunnel.md)), `VscodeRemoteDir()` (`~/.vscode-server`
— the Remote server's own per-env data dir, where a Remote-SSH client downloads its server and where
the extension installer polls, see [vscode-extension.md](vscode-extension.md)), `ServeWebDir()` and
`EditorTokenPath()` (the web editor's release folder and its token file in the per-pod CLI data dir,
both empty when that dir is unset, see [capabilities/editor.md](capabilities/editor.md)), and
`TunnelEnabled()`. The tunnel's two dirs and the Remote server's join onto the home path — the system-level [shared ZFS home](../../docs/platform/shared-home.md) — but only
the auth dir is actually shared: the controller mounts the two server dirs as per-env persistent
overlays.

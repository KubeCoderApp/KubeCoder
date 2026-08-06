# Shared VS Code Machine settings

A Machine-level setting saved through a remote VS Code session in one environment is the setting
every environment opens with. `setup.LinkSharedMachineSettings` (`internal/setup/vscodesettings.go`)
is what makes that true: it points the Remote server's own settings file at one fleet-shared file in
the shared ZFS home.

| Role | Path |
| --- | --- |
| what VS Code reads and writes | `~/.vscode-server/data/Machine/settings.json` |
| what it resolves to | `~/.vscode-server-shared/Machine-settings.json` |

The two sit in different tiers, which is the whole mechanism. `~/.vscode-server` is a **per-env
persistent overlay** ([home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md)),
so anything the Remote server writes under it belongs to one environment and dies with it.
`.vscode-server-shared` is claimed by no overlay, so it falls through to the
[shared home](../../docs/platform/shared-home.md) — and it must stay that way: adding it to the
controller's overlay list would make it per-env and silently undo the sharing.

## Establish, don't manage

The link is per-pod state, re-established on every start because the overlay it lives on comes up
empty. Each run:

1. creates the shared directory, and writes `{}` into `Machine-settings.json` **only when the file
   does not exist** — an existing one holds saved settings and is never read, rewritten or truncated;
2. creates the `~/.vscode-server/data/Machine` chain, whether or not VS Code has ever run in the pod;
3. returns immediately if the link already points at the shared file (`Readlink == target`);
4. otherwise `RemoveAll`s whatever occupies the path — a real `settings.json`, a stale link, anything
   — regardless of its contents, and creates an **absolute** symlink to the shared file.

The shared target is never removed. That whole shape mirrors the tunnel's `linkSharedAuth`
([capabilities/code-tunnel.md](capabilities/code-tunnel.md#auth-by-reference-per-env-tunnel-id-d110-refines-d088)),
which shares one device login the same way, for the same reason.

## It runs in every env pod

`run()` calls it through the main-package `establishMachineSettings`, right after `establishEnvName`
([startup-and-lifecycle.md](startup-and-lifecycle.md)) — **not** as a gating `BuildSteps` step and
**never** behind `cfg.TunnelEnabled()`. Both are load-bearing:

- `~/.vscode-server` is the Remote server's own data dir, unrelated to the code-tunnel capability. An
  env with no `codeTunnel` block is still reached by VS Code, and still gets the link.
- A failure is logged and swallowed. A gating step could not do that: returning an error would stop
  setup and keep the pod out of Ready over a settings symlink, and swallowing it inside a step would
  report `done` after failing. Keeping it out of the machine also leaves the `/readyz` step list —
  and the surface-③ contract that publishes it — untouched.

`LinkSharedMachineSettings` itself reads no capability, so the "every env pod" rule is pinned at
`establishMachineSettings`, the one seam where a gate could be written.

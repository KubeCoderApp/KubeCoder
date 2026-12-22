# Requirements on operator-owned images

Every image an environment runs — the dev container, the toolchain sidecars, the local-home
ImageVolume — is **operator configuration KubeCoder does not own** (D217). What it may say about
those images is therefore a *requirement*, never a claim about contents:
[toolchain-scope.md](../conventions/toolchain-scope.md) is the rule, and this page is the list the
rule produces. An image that does not meet a row below fails at the moment the feature is used, not
at admission.

## The dev container

The one image the agent itself runs in. Each requirement is unconditional unless a switch is named.

| Requirement | Why | Where relied on | Condition |
| --- | --- | --- | --- |
| `tmux` | every interactive session is a tmux session | `worker/internal/session/session.go`'s `runTmux`, `TmuxSessionAlive` | always |
| `bash` | `cexec` runs every remote command under a login shell | `worker/internal/cexec/cexec.go`'s `loginShell` | always |
| `sh` | single-string command steps | `worker/internal/exec/run.go`'s `OSRunner.Run` | always |
| `git` | identity and credential setup, and HEAD reads per working dir | `worker/internal/setup/github.go`'s `WireGithubAuth`, `worker/internal/cwds/cwds.go`'s `runnerGit.HeadRev` | always |
| `curl` | both generated Claude Code hooks POST to the worker over loopback — the started-session report and the turn-boundary poke | `worker/internal/setup/claude.go` (`hookScript`, `activityHookScript`) | always |
| `sudo` and `/usr/bin/apt-get` | the advisory package-install path | `worker/internal/setup/advisory.go`'s `aptBin`, `RunAdvisorySetup` (the `apt-update`/`apt-get install` steps) | always |
| `/opt/kubecoder` as an ordinary directory | two ImageVolumes mount as siblings inside it, and the kubelet will not create a mountpoint in an image | `worker/internal/execsock/daemon.go`'s `Server` (`binDir` field), [cluster-quirks.md](cluster-quirks.md) | always |
| `/usr/sbin/sshd` | the in-pod SSH transport | `worker/internal/capability/sshd.go`'s `sshdBinary` | `sshd.enabled` |
| OpenSSH 10.0 or later as that `sshd` | an open SSH or SFTP session holds the environment in use, and the worker counts sessions by the process layout 10.0 introduced; an older daemon's sessions are miscounted | `worker/internal/capability/sshd_sessions.go`'s `countAuthenticatedSessions` | `sshd.enabled` |
| `code`, with `serve-web` and every flag the worker passes it | the web editor; the VS Code tunnel; and the Remote-SSH server download | `worker/internal/capability/editor.go`'s `editorArgs`, `worker/internal/capability/codetunnel.go`'s `CodeTunnel.osSpawn` | always |

## The other images

| Image | Requirement | Where relied on |
| --- | --- | --- |
| Toolchain sidecar | `bash`. It must define **no** `command`/`args` — the composer supplies the exec daemon's ([cexec-tool-activation.md](../../worker/docs/cexec-tool-activation.md)) | [sidecars.md](../../controller/docs/kubernetes/sidecars.md) |
| Toolchain sidecar whose catalog entry declares an `activationWrapper` | an executable at that `argv[0]`, which `exec "$@"`s the command it is prepended to. One that does not resolve is a **hard error** — the command never runs, and `skipParityChecks` does not mute it | `worker/internal/cexec/cexec.go`'s `interpretPreflight`, [cexec-tool-activation.md](../../worker/docs/cexec-tool-activation.md) |
| `images.localHome` | `claude` reachable at `bin/claude` from the image root, which mounts at `$HOME/.local` (D075) | [home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md) |
| `kaniko.image` | `/kaniko/executor` | [image-builder.md](image-builder.md) |
| `samba.image` | an init script that reads the credential from the injected environment | `podcomposer.py`'s `PodComposer._samba_sidecar` |
| The tunnel-reclaim sidecar | reads the shared tunnel login through the controller's PVC | [controller-pod-containers.md](controller-pod-containers.md) |

**Any ImageVolume must be laid out so the image root is exactly what the mount path should contain**
— `subPath` is silently ignored on this cluster ([cluster-quirks.md](cluster-quirks.md)), so
narrowing is not available.

**No image may depend on writing under `$HOME/.local`.** The local-home ImageVolume mounts there
read-only — in the dev container and in every parity tool sidecar alike, whatever the pod spec says
([cluster-quirks.md](cluster-quirks.md),
[home-and-overlays.md](../../controller/docs/kubernetes/home-and-overlays.md)) — so a tool whose
cache or state directory defaults into it needs that path redirected in the image: the write itself
fails with `Read-only file system`, which surfaces as whatever that tool does with a denied write.

The two ship images an env pod mounts are **KubeCoder's own**, not operator configuration: the
worker image is `scratch` plus a static Go binary (`worker/Dockerfile`'s ship stage `FROM scratch`), and the vsix image holds
`extension.vsix` alone. This repo builds a third that no environment mounts by default — a `scratch`
image whose root satisfies the `images.localHome` row above with a stand-in `claude`, built for CI
environments rather than for an operator's
([worker/docs/claude-shim/image.md](../../worker/docs/claude-shim/image.md)). That row stays a
requirement either way: what a `localHome` image contains is still outside what KubeCoder may assert
(D217).

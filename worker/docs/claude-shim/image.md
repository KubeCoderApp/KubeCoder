# The shim image

`worker/Dockerfile.claude-shim` builds a `scratch` image carrying exactly one file — the shim binary
at `/bin/claude`. It exists so an environment can be pointed at a `claude` that is not the real
Claude Code install: which image an environment mounts as `images.localHome` is operator
configuration KubeCoder states requirements for and never owns
([../../../docs/platform/image-requirements.md](../../../docs/platform/image-requirements.md)), and
this is one image that satisfies that requirement.

**The image root *is* a home directory's `.local`**, as the root of every local-home image is. So
the binary here reaches a pod as `~/.local/bin/claude` — the path the dev container already has on
PATH, and the path `images.localHome` is required to provide.

Like the worker's own binaries image, it is **mounted and never executed** as a container
([../binary-modes.md](../binary-modes.md#packaging-and-delivery)): it carries no OS userland, no
`ENTRYPOINT` and no `EXPOSE`.

## The two stages

The **build** stage is `golang:1.26-bookworm`. It copies `worker/go.mod` and `worker/go.sum` and runs
`go mod download` *before* the source, so the module-download layer caches independently of source
edits, then builds `./cmd/claude-shim` as `claude` with `CGO_ENABLED=0 GOOS=linux
GOFLAGS=-trimpath -ldflags="-s -w"`. The name matters: the shim is argv[0]-agnostic, and `claude` is
the name the worker's launcher and its headless engine spawn.

The **ship** stage is `FROM scratch` with a single `COPY --from=build /out/claude /bin/claude`.

The build context is the **workspace root**, as every image in this repo builds with context `"."`,
so the `COPY` paths are repo-root-relative and the Go module sits under `worker/`.

Build-Main builds it in its own kaniko stage, `Build kubecoder-claude-shim image`, as
`kubecoder-claude-shim:dev-<build number>` and `…:dev-latest`; where that sits among the repo's
image builds is in
[`../../../docs/conventions/uv-workspace.md`](../../../docs/conventions/uv-workspace.md).

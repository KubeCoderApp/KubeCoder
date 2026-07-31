# The worker image (D121). The worker is NOT baked into kube-coder-dev; it ships as this small,
# self-contained `scratch` image and is distributed to the env pod as a read-only Kubernetes
# ImageVolume mounted at /opt/kubecoder. The image is never run as a container — the controller
# mounts it and launches /opt/kubecoder/bin/worker from the kube-coder-dev main container, with
# /opt/kubecoder/bin on PATH.
#
# Image layout (at the root, landing under the mount path — /opt/kubecoder for the dev container and
# every parity tool sidecar, /kubecoderenvtools/bin for the isolated build tool):
#   bin/worker            — the single static Go binary (CGO_ENABLED=0).
#   bin/cexec             — a RELATIVE symlink → worker, baked in at build time (basename dispatch
#                           routes it to cexec mode; the controller no longer creates it at runtime).
#   bin/cexecd            — a RELATIVE symlink → worker; basename dispatch routes it to the exec
#                           daemon a tool sidecar runs as its container command.
#   bin/kc                — a RELATIVE symlink → worker, baked in at build time (basename dispatch
#                           routes it to the connect/exec CLI; the env server runs under the `worker`
#                           invocation name only).
#   cexecd                — a RELATIVE symlink → bin/cexecd at the image ROOT: the isolated build
#                           tool mounts this image at /kubecoderenvtools/bin, so its daemon resolves
#                           at /kubecoderenvtools/bin/cexecd.
#   share/extension.vsix  — the packaged VS Code session-restore extension. The worker locates it
#                           relative to its own executable (the sibling ../share/extension.vsix) and
#                           installs it read-only via `code tunnel --install-extension` — no Go-embed,
#                           no runtime write.
#
# Because it is mounted, never executed, it needs no OS userland, no ENTRYPOINT, and no EXPOSE.
#
# Build context is the workspace ROOT (kaniko builds with context "."), so COPY paths are relative
# to the repo root and the Go module lives under worker/. The packaged vsix is staged at
# worker/build/extension.vsix by scripts/package-extension.sh before the build (CI asserts it is
# non-empty); a build with no prior packaging run hard-fails at the COPY below.

# ---- build: the static worker binary + the scratch image layout -----------------------
FROM golang:1.24-bookworm AS build

WORKDIR /src/worker
# Copy the module files first and pre-fetch dependencies so the module-download layer is cached
# independently of source edits (the worker pulls a TUI library — Bubble Tea + Lipgloss, D072).
COPY worker/go.mod worker/go.sum ./
RUN go mod download
COPY worker/ ./

RUN CGO_ENABLED=0 GOOS=linux GOFLAGS="-trimpath" \
    go build -ldflags="-s -w" -o /out/bin/worker ./cmd/worker

# Bake the relative cexec + cexecd + kc symlinks into the staged bin/ dir, plus the root-level
# cexecd → bin/cexecd. Every target is a relative path (not an absolute one), so the links are
# mount-path-agnostic and a tree COPY into the scratch stage preserves them (mirroring
# kube-coder-dev-local-home/Dockerfile). `cexecd` is the exec daemon a tool sidecar runs as its
# container command; the composer launches it by that name because the mode is the argv[0] basename
# (D125).
RUN cd /out/bin && ln -s worker cexec && ln -s worker cexecd && ln -s worker kc
RUN ln -s bin/cexecd /out/cexecd

# ---- ship: a self-contained scratch ImageVolume ---------------------------------------
FROM scratch

# A tree COPY of the staged layout preserves the relative symlinks (a per-file COPY of a symlink
# would dereference it).
COPY --from=build /out /
# The packaged extension rides from the kaniko build context (repo root) into the image.
COPY worker/build/extension.vsix /share/extension.vsix

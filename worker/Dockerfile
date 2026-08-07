# The worker binaries image (D121). The worker is NOT baked into kube-coder-dev; it ships as this
# small, self-contained `scratch` image and is distributed to the env pod as a read-only Kubernetes
# ImageVolume. The image is never run as a container — the controller mounts it and launches
# `worker` from the kube-coder-dev main container, with the mount directory on PATH.
#
# The image ROOT *is* the bin directory: a mount of this image lands the whole image root (this
# cluster silently ignores `subPath` on an ImageVolume — docs/platform/cluster-quirks.md), so it
# mounts at /opt/kubecoder/bin on the dev container and every parity tool sidecar, and at
# /kubecoderenvtools/bin on the build-tool sidecar that runs `cexecd` out of it.
#
# Image layout (at the root, landing under the mount path):
#   worker  — the single static Go binary (CGO_ENABLED=0).
#   cexec   — a RELATIVE symlink → worker, baked in at build time (basename dispatch routes it to
#             cexec mode; the controller no longer creates it at runtime).
#   cexecd  — a RELATIVE symlink → worker; basename dispatch routes it to the exec daemon a tool
#             sidecar runs as its container command.
#   kanikod — a RELATIVE symlink → worker; basename dispatch routes it to the image builder's daemon,
#             which the builder container runs as its command off this same mount.
#   kaniko  — a RELATIVE symlink → worker; basename dispatch routes it to the image builder's CLIENT,
#             the dev container's build command. Client and daemon are the same binary off the same
#             mounted image, which is why there is nothing to version-negotiate between them.
#   kc      — a RELATIVE symlink → worker, baked in at build time (basename dispatch routes it to
#             the connect/exec CLI; the env server runs under the `worker` invocation name only).
#   track_build.py
#           — the Jenkins build-tracking tool, copied in from tools/ai_workflow/ at build time so
#             there is one canonical copy and nothing is vendored. The image ships no interpreter
#             and is never executed, so its `#!/usr/bin/env python3` shebang resolves against
#             whatever container runs it; a sidecar without python3 gets the file and cannot run it.
#
# The packaged VS Code extension does NOT ride in this image: it is its own scratch ship image
# (vscode-extension/Dockerfile), mounted as the `share` sibling of this one, where the worker
# resolves it relative to its own executable (../share/extension.vsix).
#
# Because it is mounted, never executed, it needs no OS userland, no ENTRYPOINT, and no EXPOSE.
#
# Build context is the workspace ROOT (kaniko builds with context "."), so COPY paths are relative
# to the repo root and the Go module lives under worker/.

# ---- build: the static worker binary + the scratch image layout -----------------------
FROM golang:1.24-bookworm AS build

WORKDIR /src/worker
# Copy the module files first and pre-fetch dependencies so the module-download layer is cached
# independently of source edits (the worker pulls a TUI library — Bubble Tea + Lipgloss, D072).
COPY worker/go.mod worker/go.sum ./
RUN go mod download
COPY worker/ ./

RUN CGO_ENABLED=0 GOOS=linux GOFLAGS="-trimpath" \
    go build -ldflags="-s -w" -o /out/worker ./cmd/worker

# Bake the relative cexec + cexecd + kaniko + kanikod + kc symlinks beside the binary. Every target is
# a relative path (not an absolute one), so the links are mount-path-agnostic and a tree COPY into the
# scratch stage preserves them (mirroring kube-coder-dev-local-home/Dockerfile). `cexecd` is the exec
# daemon a tool sidecar runs as its container command and `kanikod` the image builder's; the composer
# launches each by that name because the mode is the argv[0] basename (D125). `kaniko` is the
# builder's client, reached from the dev container over the same mount.
RUN cd /out && ln -s worker cexec && ln -s worker cexecd && ln -s worker kaniko && ln -s worker kanikod && ln -s worker kc

# Staged last: an edit to the script re-runs only this layer, never the Go build above. COPY
# preserves the source mode, and the file is 100755 in git, so it lands executable.
COPY tools/ai_workflow/track_build.py /out/track_build.py

# ---- ship: a self-contained scratch ImageVolume ---------------------------------------
FROM scratch

# A tree COPY of the staged layout preserves the relative symlinks (a per-file COPY of a symlink
# would dereference it).
COPY --from=build /out /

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
#   imagebuilder/kaniko
#           — a RELATIVE symlink → ../worker; basename dispatch routes it to the image builder's
#             CLIENT, the dev container's build command. Client and daemon are the same binary off
#             the same mounted image, which is why there is nothing to version-negotiate between
#             them. It is the one entry NOT at the root — see the ship stage for why — so the
#             composer puts this directory on the dev container's PATH beside the root
#             (WORKER_IMAGE_BUILDER_BIN_DIR in controller/src/kubecoder_controller/podcomposer.py).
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

# Bake the relative cexec + cexecd + kanikod + kc symlinks beside the binary. Every target is a
# relative path (not an absolute one), so the links are mount-path-agnostic and a tree COPY into the
# scratch stage preserves them (mirroring kube-coder-dev-local-home/Dockerfile). `cexecd` is the exec
# daemon a tool sidecar runs as its container command and `kanikod` the image builder's; the composer
# launches each by that name because the mode is the argv[0] basename (D125).
RUN cd /out && ln -s worker cexec && ln -s worker cexecd && ln -s worker kanikod && ln -s worker kc

# The builder's CLIENT link is staged here under a different name, OUTSIDE /out, and gets its real
# name from the ship stage's COPY. `../worker` is deliberately dangling in this stage: it is written
# for where the link lands, one directory below the image root.
RUN mkdir /imagebuilder && ln -s ../worker /imagebuilder/client

# Staged last: an edit to the script re-runs only this layer, never the Go build above. COPY
# preserves the source mode, and the file is 100755 in git, so it lands executable.
COPY tools/ai_workflow/track_build.py /out/track_build.py

# ---- ship: a self-contained scratch ImageVolume ---------------------------------------
FROM scratch

# The client link, renamed on the way in. THIS IMAGE IS BUILT BY KANIKO, and kaniko cannot ship an
# entry called `kaniko` — two independent mechanisms in pkg/util/fs_util.go, both verified against a
# real build:
#   - saving a cross-stage dependency copies with `skipKanikoDir`, whose Skip is
#     `strings.HasSuffix(src, "/kaniko")` — so ANY entry named `kaniko`, at any depth inside a
#     `COPY --from=` source tree, is silently dropped before the ship stage ever sees it. Hence the
#     staged name above and this rename: the saved path must not end in `/kaniko`.
#   - `/kaniko` is kaniko's own directory, first in `defaultIgnoreList`, filtered out of every
#     snapshot — so the root of this image is closed to that name whatever the source is called.
# The single COPY source keeps the symlink a symlink (CopySymlink, not a dereference). It goes
# BEFORE the tree so the link is still dangling when this layer is snapshotted: kaniko adds a
# symlink's resolved target to the layer that creates it, and the other way round that is a second
# 13 MB copy of the binary in the image the controller pulls on every env start.
COPY --from=build /imagebuilder/client /imagebuilder/kaniko

# A tree COPY of the staged layout preserves the relative symlinks (a per-file COPY of a symlink
# would dereference it).
COPY --from=build /out /

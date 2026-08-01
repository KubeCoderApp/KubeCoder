# The VS Code session-restore extension ship image (D095/D121). It carries exactly one file — the
# packaged `.vsix` at the image ROOT — and is distributed to the env pod's DEV CONTAINER ONLY as a
# read-only Kubernetes ImageVolume, mounted at /opt/kubecoder/share: the `share` sibling of the
# worker binaries volume at /opt/kubecoder/bin. The worker resolves the extension relative to its
# own executable (../share/extension.vsix) and installs it read-only via
# `code tunnel --install-extension` — no Go-embed, no runtime write. No tool sidecar mounts it.
#
# The vsix sits at the image root rather than under a share/ directory because this cluster
# silently ignores `subPath` on an ImageVolume: a mount lands the whole image root
# (docs/platform/cluster-quirks.md).
#
# Because it is mounted, never executed, it needs no OS userland, no ENTRYPOINT, and no EXPOSE.
#
# Build context is the workspace ROOT (kaniko builds with context "."), so the COPY path is
# relative to the repo root. The vsix is staged at worker/build/extension.vsix by
# worker/scripts/package-extension.sh before the build (CI asserts it is non-empty); a build with
# no prior packaging run hard-fails at the COPY below.
FROM scratch

COPY worker/build/extension.vsix /extension.vsix

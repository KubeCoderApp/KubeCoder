# The worker-app image (D036). The worker is NOT baked into kube-coder-dev; it ships as
# this small image and is mapped into the env pod at runtime: an init container copies the
# binary into a shared emptyDir, and the kube-coder-dev main container runs it from there.
#
# The worker is a single static Go binary (CGO_ENABLED=0), so the image carries exactly one
# executable staged at /opt/kubecoder-worker/worker — no managed Python, no venv, no /opt/kc
# bundle. The shared volume mounts at /opt/kubecoder-worker; the main container execs
# /opt/kubecoder-worker/worker.
#
# Build context is the workspace ROOT (kaniko builds with context "."), so COPY paths are
# relative to the repo root and the Go module lives under worker/.

# ---- build: the static worker binary --------------------------------------------------
FROM golang:1.24-bookworm AS build

WORKDIR /src/worker
COPY worker/go.mod ./
# The contracts package is committed in-tree (no external module deps); copy the module and
# build it. There is no go.sum because the module pulls no third-party dependencies.
COPY worker/ ./

RUN CGO_ENABLED=0 GOOS=linux GOFLAGS="-trimpath" \
    go build -ldflags="-s -w" -o /out/worker ./cmd/worker

# ---- ship: holds the binary; copied out by an init container ---------------------------
FROM registry:5000/debian

COPY --from=build /out/worker /opt/kubecoder-worker/worker

EXPOSE 44555
ENTRYPOINT ["/opt/kubecoder-worker/worker"]

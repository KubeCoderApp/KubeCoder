# Build context is the workspace ROOT (so the uv workspace + kubecoder-contracts are
# visible). Single-stage on registry:5000/python (which already carries uv): the venv's
# python symlink stays valid because build and run share the same image. Can be slimmed
# to a multi-stage build once the build/runtime python versions are pinned to match.
FROM registry:5000/python

# The homelab root, landed in this image rather than in the shared registry:5000/python base
# so the added trust reaches the controller alone. It has two jobs: the trust store below
# serves every ordinary TLS client, and `step` gets the same file by path because it has NO
# system-trust fallback (`step ca health --ca-url https://ca.home` answers "requires the
# '--root' flag"). The controller signs each env's SSH host key against https://ca.home.
#
# REQUIRES a rotation-inventory row: this is an out-of-repo copy of homelab-root.crt, listed
# in Ansible's docs/runbooks/step-ca-root-rotation.md as KubeCoder/controller/homelab-root.crt.
# Moving or renaming the file makes that inventory wrong.
COPY controller/homelab-root.crt /usr/local/share/ca-certificates/homelab-root.crt

# tini for correct PID-1 signal handling; git because the controller clones each env's
# repos onto the ZFS share itself (D045) — GitClient shells out to `git`; step-cli because
# the controller shells out to `step ssh certificate` to sign env SSH host keys. The
# smallstep apt repo is added the way kube-coder-iac-toolchain adds it; its signing key is
# served already armoured, so no gnupg is needed to install it.
RUN install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://packages.smallstep.com/keys/apt/repo-signing-key.gpg \
        -o /etc/apt/keyrings/smallstep.asc \
    && printf '%s\n' \
        'Types: deb' \
        'URIs: https://packages.smallstep.com/stable/debian' \
        'Suites: debs' \
        'Components: main' \
        'Signed-By: /etc/apt/keyrings/smallstep.asc' \
        > /etc/apt/sources.list.d/smallstep.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends tini git step-cli \
    && update-ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app

ENV UV_PYTHON_PREFERENCE=only-system \
    UV_COMPILE_BYTECODE=1
RUN uv sync --frozen --package kubecoder-controller --no-dev --no-editable

ENV PATH="/app/.venv/bin:${PATH}"
EXPOSE 8080
ENTRYPOINT ["tini", "--"]
CMD ["kubecoder-controller"]

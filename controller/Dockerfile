# Build context is the workspace ROOT (so the uv workspace + kubecoder-contracts are
# visible). Single-stage on the upstream python image: the venv's python symlink stays
# valid because build and run share the same image.
FROM python:3.14-slim

# uv, pinned, from its own distroless image — upstream's documented way to put it in an
# image. The base carries none, and `uv sync` below is the whole install step.
COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /uvx /bin/

# curl + ca-certificates fetch the smallstep repo's signing key; tini for correct PID-1 signal
# handling; git because the controller clones each env's repos onto the ZFS share itself (D045)
# — GitClient shells out to `git`; step-cli because the controller shells out to
# `step ssh certificate` to sign env SSH host keys. The smallstep apt repo is added the way
# kube-coder-iac-toolchain adds it; its signing key is served already armoured, so no gnupg is
# needed to install it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && install -m 0755 -d /etc/apt/keyrings \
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

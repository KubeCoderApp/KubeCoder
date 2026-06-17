# The worker-app image (D036). The worker is NOT baked into kube-coder-dev; it ships as
# this small image and is mapped into the env pod at runtime: an init container copies the
# app into a shared emptyDir, and the kube-coder-dev main container runs it from there.
#
# Mapping a Python app into a *different* base image is the trick. We make the worker fully
# self-contained under a single fixed prefix, /opt/kc: a uv-managed standalone CPython
# (python-build-standalone, relocatable) plus the project venv, both under /opt/kc. The init
# container does `cp -a /opt/kc/. <shared>`; the main container mounts that volume back at
# /opt/kc, so every absolute path (interpreter, venv symlinks, console-script shebangs)
# resolves — and kube-coder-dev needs no Python of its own.
#
# Build context is the workspace ROOT (kaniko builds with context "."). Base carries uv.

# ---- build: assemble /opt/kc (managed Python + venv) -------------------------------------
FROM registry:5000/python AS build

ENV UV_PYTHON_INSTALL_DIR=/opt/kc/python \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_PROJECT_ENVIRONMENT=/opt/kc/venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

WORKDIR /src
COPY . /src
# Standalone CPython under /opt/kc/python, then the worker (+ contracts) installed as built
# wheels into /opt/kc/venv (--no-editable: no dependency on the /src tree at runtime).
RUN uv python install 3.13 \
    && uv sync --frozen --package kubecoder-worker --no-dev --no-editable

# ---- ship: holds /opt/kc; runnable standalone, or copied out by an init container --------
FROM registry:5000/python

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /opt/kc /opt/kc

ENV PATH="/opt/kc/venv/bin:${PATH}"
EXPOSE 9000
ENTRYPOINT ["tini", "--"]
CMD ["kubecoder-worker"]

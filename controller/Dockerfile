# Build context is the workspace ROOT (so the uv workspace + kubecoder-contracts are
# visible). Single-stage on registry:5000/python (which already carries uv): the venv's
# python symlink stays valid because build and run share the same image. Can be slimmed
# to a multi-stage build once the build/runtime python versions are pinned to match.
FROM registry:5000/python

# tini for correct PID-1 signal handling; git because the controller clones each env's
# repos onto the ZFS share itself (D045) — GitClient shells out to `git`.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini git \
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

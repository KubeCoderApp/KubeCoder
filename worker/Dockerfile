# Phase 0 skeleton image (standalone runnable, for the chart substrate). In Phase 2 this
# becomes the small worker-app image that an init container copies into a shared emptyDir,
# run by the kube-coder-dev main container (D036) — it is NOT baked into kube-coder-dev.
#
# Build context is the workspace ROOT. Single-stage on registry:5000/python (carries uv).
FROM registry:5000/python

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app

ENV UV_PYTHON_PREFERENCE=only-system \
    UV_COMPILE_BYTECODE=1
RUN uv sync --frozen --package kubecoder-worker --no-dev --no-editable

ENV PATH="/app/.venv/bin:${PATH}"
EXPOSE 9000
ENTRYPOINT ["tini", "--"]
CMD ["kubecoder-worker"]

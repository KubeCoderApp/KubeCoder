# Build context is the workspace ROOT. Single-stage on registry:5000/python (carries uv).
FROM registry:5000/python

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app

ENV UV_PYTHON_PREFERENCE=only-system \
    UV_COMPILE_BYTECODE=1
RUN uv sync --frozen --package kubecoder-mcp --no-dev --no-editable

ENV PATH="/app/.venv/bin:${PATH}"
EXPOSE 8080
ENTRYPOINT ["tini", "--"]
CMD ["kubecoder-mcp"]

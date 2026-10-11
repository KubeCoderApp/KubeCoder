# Build context is the workspace ROOT. Single-stage on the upstream python image; uv is
# pinned, copied from its own distroless image the way upstream documents.
FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /uvx /bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# The dev-tunnel server the CLI runs needs a glibc build, so the base is Debian (python:slim),
# never scratch/musl. CLI fetched from update.code.visualstudio.com (latest stable, cli-linux-x64).
RUN curl -fsSL "https://update.code.visualstudio.com/latest/cli-linux-x64/stable" \
        -o /tmp/vscode-cli.tar.gz \
    && tar -xzf /tmp/vscode-cli.tar.gz -C /usr/local/bin \
    && rm /tmp/vscode-cli.tar.gz \
    && code --version

WORKDIR /app
COPY . /app

ENV UV_PYTHON_PREFERENCE=only-system \
    UV_COMPILE_BYTECODE=1
RUN uv sync --frozen --package kubecoder-tunnel-reclaim --no-dev --no-editable

# PYTHONUNBUFFERED: the actuator logs to stdout, which is a pipe under the kubelet.
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PORT=8092
EXPOSE 8092
ENTRYPOINT ["tini", "--"]
CMD ["kubecoder-tunnel-reclaim"]

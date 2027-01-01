# The manual image (kubecoder-manual): the MkDocs site, built strict, served by nginx
# as the controller pod's `manual` sidecar on port 8081.
#
# Build context is the workspace ROOT (kaniko builds with context "."), so COPY paths are relative
# to the repo root and the manual lives under manual/.
#
# The builder stage is THE structural gate for the whole manual: `mkdocs build --strict` turns a
# broken internal link, a nav entry pointing at a missing page, and a page missing from the nav into
# a failed image build. Nothing else checks the manual's structure.

# ---- build: the static site ------------------------------------------------------------------
FROM python:3.14-slim AS build

# uv, pinned, from its own distroless image — upstream's documented way to put it in an image.
COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /uvx /bin/

WORKDIR /app
COPY . /app

# The manual's toolchain is a dependency GROUP in the workspace root's pyproject.toml, locked in
# uv.lock: `--only-group manual` installs mkdocs + Material + llmstxt and nothing else — no
# workspace member, no dev group — so this stage stays a one-liner and mkdocs stays out of every
# app's image.
ENV UV_PYTHON_PREFERENCE=only-system
RUN uv sync --frozen --only-group manual

# The origin baked into every absolute URL the build mints (<link rel="canonical">, sitemap.xml, the
# llms.txt entries), read by mkdocs.yml's !ENV tag into site_url. Nothing passes this arg — CI least
# of all — so what the site carries is the default, and that default is a PLACEHOLDER: the ship
# stage's /docker-entrypoint.d script below rewrites it per instance at container start.
ARG MANUAL_URL=https://kubecoder.example.com/help/
ENV KUBECODER_MANUAL_URL=$MANUAL_URL

RUN uv run --no-sync mkdocs build --strict -f manual/mkdocs.yml --site-dir /site

# ---- ship: plain nginx -----------------------------------------------------------------------
FROM nginx:alpine

COPY manual/nginx.conf /etc/nginx/nginx.conf

# The site lands under `help/`, so nginx serves it AT /help/: the ingress proxies the prefix through
# rather than stripping it (docs/platform/controller-ingress.md).
COPY --from=build /site /usr/share/nginx/html/help

# The desktop VS Code extension's published artifacts (slice 181): the packaged VSIX and the
# version manifest its self-update polls, staged into vscode-desktop/build/ by
# vscode-desktop/scripts/package-extension.sh, which CI runs before this image is built. They stand
# OUTSIDE the nginx root, since the package still has the example address in it: the second script
# below writes the one that is served next to the manual, where the ingress routes /desktop/. A
# build with no prior packaging run fails at this COPY.
COPY vscode-desktop/build /usr/share/kubecoder-desktop

# The instance's own address and DNS suffix are written in at container START, from its
# externalBaseUrl and exposure.dnsSuffix: one image serves every stage and the artifact a promotion
# carries to production is the one dev validated (D178).
# The stock nginx entrypoint runs both scripts before nginx starts, because the image sets no
# ENTRYPOINT; they need the executable bit to be run rather than skipped. The second one runs the
# Python file beside it, which the entrypoint itself ignores.
RUN apk add --no-cache python3
COPY manual/docker-entrypoint.d/40-substitute-manual-origin.sh /docker-entrypoint.d/
COPY manual/docker-entrypoint.d/50-publish-desktop-extension.sh /docker-entrypoint.d/
COPY manual/docker-entrypoint.d/publish_desktop_extension.py /docker-entrypoint.d/

# The second script fails quietly at container start, so the build runs it once, into a directory of
# its own: an image that can't write an address into this package is never pushed.
RUN KUBECODER_EXTERNAL_BASE_URL=https://kubecoder.example.com \
        /docker-entrypoint.d/50-publish-desktop-extension.sh /usr/share/kubecoder-desktop /tmp/desktop \
    && test -s /tmp/desktop/latest.json \
    && rm -r /tmp/desktop

# Fail the image build on a broken nginx config — CI never runs this container, so this is the only
# automated check the config gets before prd.
RUN nginx -t

EXPOSE 8081
CMD ["nginx", "-g", "daemon off;"]

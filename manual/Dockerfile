# The manual image (registry:5000/kubecoder-manual): the MkDocs site, built strict, served by nginx
# as the controller pod's `manual` sidecar on port 8081.
#
# Build context is the workspace ROOT (kaniko builds with context "."), so COPY paths are relative
# to the repo root and the manual lives under manual/.
#
# The builder stage is THE structural gate for the whole manual: `mkdocs build --strict` turns a
# broken internal link, a nav entry pointing at a missing page, and a page missing from the nav into
# a failed image build. Nothing else checks the manual's structure.

# ---- build: the static site ------------------------------------------------------------------
FROM registry:5000/python AS build

WORKDIR /app
COPY . /app

# The manual's toolchain is a dependency GROUP in the workspace root's pyproject.toml, locked in
# uv.lock: `--only-group manual` installs mkdocs + Material + llmstxt and nothing else — no
# workspace member, no dev group — so this stage stays a one-liner and mkdocs stays out of every
# app's image.
ENV UV_PYTHON_PREFERENCE=only-system
RUN uv sync --frozen --only-group manual

RUN uv run --no-sync mkdocs build --strict -f manual/mkdocs.yml --site-dir /site

# ---- ship: plain nginx -----------------------------------------------------------------------
FROM nginx:alpine

COPY manual/nginx.conf /etc/nginx/nginx.conf

# The site lands under `help/`, so nginx serves it AT /help/: the ingress proxies the prefix through
# rather than stripping it (docs/platform/controller-ingress.md).
COPY --from=build /site /usr/share/nginx/html/help

# Fail the image build on a broken nginx config — CI never runs this container, so this is the only
# automated check the config gets before prd.
RUN nginx -t

EXPOSE 8081
CMD ["nginx", "-g", "daemon off;"]

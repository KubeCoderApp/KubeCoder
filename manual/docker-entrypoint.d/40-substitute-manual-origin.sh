#!/bin/sh
# Stamps the serving instance's own origin into the built manual, at container start.
#
# One image serves every stage (D178): the site is built with the sentinel origin
# https://kubecoder.home baked into every absolute-URL surface — <link rel="canonical">,
# sitemap.xml, sitemap.xml.gz, llms.txt, llms-full.txt and the per-page .md bodies the llmstxt
# plugin emits — and this rewrites them to KUBECODER_EXTERNAL_BASE_URL (the chart passes
# controllerConfig.externalBaseUrl verbatim) before nginx starts. The stock nginx entrypoint runs
# every executable *.sh in /docker-entrypoint.d/, and this image overrides no ENTRYPOINT.
#
# The image is nginx:alpine, so POSIX sh and BusyBox sed: nothing below may use a GNU extension.
# Every gate that executes this script runs it in GNU userland, so a GNU-ism passes green here and
# fails in the image.
#
# Only the manual's own tree is walked. /usr/share/nginx/html/desktop, its sibling under the same
# nginx root, holds the published VSIX and a manifest whose url is already relative.
set -eu

docroot="${1:-/usr/share/nginx/html/help}"

origin="${KUBECODER_EXTERNAL_BASE_URL:-}"
if [ -z "$origin" ]; then
    exit 0
fi
while [ "${origin%/}" != "$origin" ]; do
    origin="${origin%/}"
done
if [ "$origin" = "https://kubecoder.home" ]; then
    exit 0
fi

# The sentinel occurs in two forms and they take different replacements: a URL takes the origin
# whole, a bare hostname in prose takes the origin's host alone, or it grows a second scheme. Both
# forms are parked on a placeholder before either is expanded, so an origin whose own host ends in
# the sentinel host (https://help.kubecoder.home) is not rewritten a second time.
host="${origin#*://}"
park_origin='s|https://kubecoder\.home|@@KUBECODER_ORIGIN@@|g'
park_host='s|kubecoder\.home|@@KUBECODER_HOST@@|g'
expand_origin="s|@@KUBECODER_ORIGIN@@|$origin|g"
expand_host="s|@@KUBECODER_HOST@@|$host|g"

# grep gates the rewrite so the tree's images are read but never written.
find "$docroot" -type f ! -name '*.gz' \
    -exec grep -q 'kubecoder\.home' {} \; \
    -exec sed -i -e "$park_origin" -e "$park_host" -e "$expand_origin" -e "$expand_host" {} \;

# sitemap.xml.gz carries its own copy of every absolute URL and no text tool can see it: MkDocs core
# writes it beside sitemap.xml, and nginx serves it as a plain file (gzip_static is off), so it is
# substituted as a compressed stream.
find "$docroot" -type f -name '*.gz' | while read -r gz; do
    gzip -cd "$gz" \
        | sed -e "$park_origin" -e "$park_host" -e "$expand_origin" -e "$expand_host" \
        | gzip -c > "$gz.new"
    mv "$gz.new" "$gz"
done

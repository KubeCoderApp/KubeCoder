#!/bin/sh
# Writes the serving instance's own names into the built manual, at container start.
#
# One image serves every stage (D178), so the site is built with a placeholder for each of the two
# names a reader copies, and this rewrites both before nginx starts:
#
#   https://kubecoder.example.com   the manual's own address, from KUBECODER_EXTERNAL_BASE_URL (the
#                                   chart passes controllerConfig.externalBaseUrl verbatim)
#   envs.example.com                the suffix environments are named under, from
#                                   KUBECODER_DNS_SUFFIX (controllerConfig.exposure.dnsSuffix)
#
# They stand in the page prose and in every surface the build derives from it: the search index,
# <link rel="canonical">, sitemap.xml, sitemap.xml.gz, llms.txt, llms-full.txt and the per-page .md
# bodies the llmstxt plugin emits. The stock nginx entrypoint runs every executable *.sh in
# /docker-entrypoint.d/, and this image overrides no ENTRYPOINT.
#
# The image is nginx:alpine, so POSIX sh and BusyBox sed: nothing below may use a GNU extension.
# Every gate that executes this script runs it in GNU userland, so a GNU-ism passes green here and
# fails in the image.
#
# Only the manual's own tree is walked. /usr/share/nginx/html/desktop, its sibling under the same
# nginx root, holds the published VSIX and a manifest whose url is already relative.
set -eu

docroot="${1:-/usr/share/nginx/html/help}"

# A name this instance is not given is written back as the placeholder it stands for.
origin="${KUBECODER_EXTERNAL_BASE_URL:-https://kubecoder.example.com}"
suffix="${KUBECODER_DNS_SUFFIX:-envs.example.com}"
while [ "${origin%/}" != "$origin" ]; do
    origin="${origin%/}"
done

# The address occurs in two forms and they take different replacements: a URL takes the origin whole,
# a bare hostname in prose takes the origin's host alone, or it grows a second scheme. All three
# placeholders are parked on a token before any is expanded, so an instance whose own names contain
# one (https://help.kubecoder.example.com) is not rewritten a second time.
host="${origin#*://}"
set -- \
    -e 's|https://kubecoder\.example\.com|@@KUBECODER_ORIGIN@@|g' \
    -e 's|kubecoder\.example\.com|@@KUBECODER_HOST@@|g' \
    -e 's|envs\.example\.com|@@KUBECODER_DNS_SUFFIX@@|g' \
    -e "s|@@KUBECODER_ORIGIN@@|$origin|g" \
    -e "s|@@KUBECODER_HOST@@|$host|g" \
    -e "s|@@KUBECODER_DNS_SUFFIX@@|$suffix|g"

# grep gates the rewrite so the tree's images are read but never written.
find "$docroot" -type f ! -name '*.gz' \
    -exec grep -q -e 'kubecoder\.example\.com' -e 'envs\.example\.com' {} \; \
    -exec sed -i "$@" {} \;

# sitemap.xml.gz carries its own copy of every absolute URL and no text tool can see it: MkDocs core
# writes it beside sitemap.xml, and nginx serves it as a plain file (gzip_static is off), so it is
# substituted as a compressed stream.
find "$docroot" -type f -name '*.gz' | while read -r gz; do
    gzip -cd "$gz" | sed "$@" | gzip -c > "$gz.new"
    mv "$gz.new" "$gz"
done

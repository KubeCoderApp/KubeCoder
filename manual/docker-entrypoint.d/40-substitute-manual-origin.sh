#!/bin/sh
# Writes the manual that is served, with the serving instance's own names in it.
#
# One image serves every stage (D178), so the site is built with a placeholder for each of the two
# names a reader copies. The image holds it as it was built, where nginx doesn't serve it, and this
# writes the one that is served from it, at container start:
#
#   https://kubecoder.example.com   the manual's own address, from KUBECODER_EXTERNAL_BASE_URL (the
#                                   chart passes controllerConfig.externalBaseUrl verbatim). An
#                                   instance without one keeps the placeholder
#   envs.example.com                the suffix environments are named under, from
#                                   KUBECODER_DNS_SUFFIX (controllerConfig.exposure.dnsSuffix). On an
#                                   instance without one an environment has no name, and a passage
#                                   that gives its address leads to the IP address on its card
#
# They stand in the page prose and in every surface the build derives from it: the search index,
# <link rel="canonical">, sitemap.xml, sitemap.xml.gz, llms.txt, llms-full.txt and the per-page .md
# bodies the llmstxt plugin emits. The stock nginx entrypoint runs every executable *.sh in
# /docker-entrypoint.d/, and this image overrides no ENTRYPOINT.
#
# follow_own_address.py runs it again, with nginx serving, each time it learns another address. So
# every file is written aside and moved in, and whoever loads one gets the old or the new one whole.
#
# The image is nginx:alpine, so POSIX sh and BusyBox sed: nothing below may use a GNU extension.
# Every gate that executes this script runs it in GNU userland, so a GNU-ism passes green here and
# fails in the image's own build, which runs it once.
#
# Only the manual's own tree is written. Its sibling under the same nginx root, the published desktop
# extension, is 50-publish-desktop-extension.sh's to write.
set -eu

built="${1:-/usr/share/kubecoder-manual}"
served="${2:-/usr/share/nginx/html/help}"

# It succeeds whatever fails: the stock nginx entrypoint stops the container on a script that
# doesn't, and without this container the controller's pod takes no traffic.
aside=
finish() {
    status=$?
    [ -z "$aside" ] || rm -rf "$aside"
    [ "$status" -eq 0 ] || echo "$0: failed to write the manual with this instance's names"
    exit 0
}
trap finish EXIT

origin="${KUBECODER_EXTERNAL_BASE_URL:-}"
while [ "${origin%/}" != "$origin" ]; do
    origin="${origin%/}"
done
origin="${origin:-https://kubecoder.example.com}"
suffix="${KUBECODER_DNS_SUFFIX:-}"

# The address occurs in two forms and they take different replacements: a URL takes the origin whole,
# a bare hostname in prose takes the origin's host alone, or it grows a second scheme. All three
# placeholders are parked on a token before any is expanded, so an instance whose own names contain
# one (https://help.kubecoder.example.com) is not rewritten a second time.
host="${origin#*://}"
set -- \
    -e 's|https://kubecoder\.example\.com|@@KUBECODER_ORIGIN@@|g' \
    -e 's|kubecoder\.example\.com|@@KUBECODER_HOST@@|g'
if [ -n "$suffix" ]; then
    set -- "$@" -e 's|envs\.example\.com|@@KUBECODER_DNS_SUFFIX@@|g'
else
    # The environment's name alone, in either form that the site writes its angle brackets in. What
    # has the suffix without it, a pattern over every environment or the key's own sample, stays. The
    # first line is the name of a port that asks for HTTPS: without a suffix its link has none, and
    # the port's own number.
    address="\\1IP address on the environment's card\\2"
    set -- "$@" \
        -e "s#https://[^/ ]*\.(<|&lt;)env-id(>|&gt;)\.envs\.example\.com#https://$address:\\1port\\2#g" \
        -e "s#(<|&lt;)env-id(>|&gt;)\.envs\.example\.com#$address#g"
fi
set -- "$@" \
    -e "s|@@KUBECODER_ORIGIN@@|$origin|g" \
    -e "s|@@KUBECODER_HOST@@|$host|g" \
    -e "s|@@KUBECODER_DNS_SUFFIX@@|$suffix|g"

aside="$(mktemp -d "$served.XXXXXX")"

find "$built" -type d | while read -r dir; do
    mkdir -p "$served${dir#"$built"}"
done

# grep gates the rewrite so the site's images are never run through sed. sitemap.xml.gz carries its
# own copy of every absolute URL and grep can't see it: MkDocs core writes it beside sitemap.xml, and
# nginx serves it as a plain file (gzip_static is off), so it is substituted as a compressed stream.
find "$built" -type f | while read -r file; do
    case "$file" in
        *.gz) gzip -cd "$file" | sed -E "$@" | gzip -c > "$aside/file" ;;
        *)
            if grep -q -e 'kubecoder\.example\.com' -e 'envs\.example\.com' "$file"; then
                sed -E "$@" "$file" > "$aside/file"
            else
                cp -p "$file" "$aside/file"
            fi
            ;;
    esac
    mv "$aside/file" "$served${file#"$built"}"
done

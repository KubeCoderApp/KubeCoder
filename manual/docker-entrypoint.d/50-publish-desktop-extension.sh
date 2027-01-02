#!/bin/sh
# Offers the desktop extension below /desktop/ with the serving instance's own address in it, at
# container start.
#
# The image holds the package as the build made it, where nginx doesn't serve it: both of its
# addresses are still the example's. publish_desktop_extension.py, beside this script, writes the
# package that is served, from KUBECODER_EXTERNAL_BASE_URL. follow_own_address.py runs this again,
# with nginx serving, each time it learns another address.
#
# It is that package or none. An installed extension takes any newer version it is offered, and one
# that then asks the example address for its updates never finds its way back. So an instance without
# an address, or a rewrite that fails, leaves /desktop/ empty, and a window's update check finds
# nothing there and tries again later.
#
# No `set -e`, and the last command succeeds: the stock nginx entrypoint stops the container on a
# script that fails, and without this container the controller's pod takes no traffic.

staged="${1:-/usr/share/kubecoder-desktop}"
served="${2:-/usr/share/nginx/html/desktop}"

python3 "${0%/*}/publish_desktop_extension.py" "$staged" "$served" || {
    rm -rf "$served"
    echo "$0: this instance offers no desktop extension"
}

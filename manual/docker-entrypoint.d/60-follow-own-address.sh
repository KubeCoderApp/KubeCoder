#!/bin/sh
# Has the manual and the desktop extension follow the address that the controller found for
# KubeCoder, on an instance whose settings hold none.
#
# The load balancer may give that address long after this container's start, and another one later. So
# follow_own_address.py, beside this script, goes on asking the controller in the same pod, and runs
# the two scripts before this one again with each address it learns. It stays behind in the
# background: nginx starts without waiting for it, and for the controller neither.
#
# An instance with KUBECODER_EXTERNAL_BASE_URL set has its address in both already, and asks nobody.

[ -z "${KUBECODER_EXTERNAL_BASE_URL:-}" ] || exit 0

# The controller's own port in the pod, and the seconds from one question to the next.
[ $# -gt 0 ] || set -- http://127.0.0.1:8080 10
python3 "${0%/*}/follow_own_address.py" "$@" &

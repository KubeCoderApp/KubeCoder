#!/bin/sh

set -e

if [ $# -gt 0 ]; then
    exec "$@"
fi

if [ -d /docker-entrypoint-init.d ]; then
    for f in /docker-entrypoint-init.d/*.sh; do
        echo "Executing $f"
        $f
    done
fi

# This had "ionice -c 3 " in front of smbd. This lowers the IO
# priority of this Samba server. I don't believe I want that.

exec smbd -F --no-process-group < /dev/null

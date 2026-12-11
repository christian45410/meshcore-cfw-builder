#!/bin/sh
# Fix ownership of the cache volumes, then run the server as the "builder" user.
set -e
if [ "$(id -u)" = "0" ]; then
    for dir in "$PLATFORMIO_CORE_DIR" "$MESHCORE_MIRROR_DIR"; do
        mkdir -p "$dir"
        # Volumes created by older, root-run versions of this image are owned by root
        if [ "$(stat -c %u "$dir")" != "1000" ]; then
            echo "Fixing ownership of $dir ..."
            chown -R builder:builder "$dir"
        fi
    done
    exec setpriv --reuid=builder --regid=builder --init-groups env HOME=/home/builder "$@"
fi
exec "$@"

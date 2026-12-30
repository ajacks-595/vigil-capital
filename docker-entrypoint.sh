#!/bin/sh
set -e

# Ensure the persistent data volume is writable by the unprivileged app user,
# even if its ownership drifted (e.g. a backup restored into the volume as
# root, or a UID change). Runs as root on entry, then drops privileges.
if [ "$(id -u)" = "0" ]; then
  mkdir -p /data
  chown -R appuser:appuser /data 2>/dev/null || true
  exec gosu appuser "$@"
fi

exec "$@"

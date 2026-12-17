#!/bin/sh
# Runs as root only long enough to give /config to PUID:PGID, then drops to that user.
set -e
umask 027
if [ "$(id -u)" = "0" ]; then
  chown -R "$PUID:$PGID" /config
  exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups -- \
    /opt/venv/bin/uvicorn highbarr.main:get_app --factory --host 0.0.0.0 --port "$HIGHBARR_PORT"
fi
exec /opt/venv/bin/uvicorn highbarr.main:get_app --factory --host 0.0.0.0 --port "$HIGHBARR_PORT"

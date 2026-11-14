#!/bin/sh
# Prepare the /data volume, then run EAIR as the unprivileged `app` user.
set -e

mkdir -p /data
if [ ! -f /data/.env ]; then
    # First start: begin from the example settings. HOST/PORT/DATABASE_PATH
    # come from the container environment, which overrides this file.
    cp /app/.env.example /data/.env
    echo "EAIR: created /data/.env from .env.example — finish setup in the web UI."
fi

# Inside a container the app listens on 0.0.0.0, and EAIR refuses to start on a
# non-loopback address without a terminal password. If none is set yet,
# generate one, save it in /data/.env and print it ONCE.
if [ -z "${TERMINAL_PASSWORD:-}" ] && \
   ! grep -Eq '^TERMINAL_PASSWORD=.+' /data/.env; then
    PW="$(python -c 'import secrets; print(secrets.token_urlsafe(18))')"
    grep -v '^TERMINAL_PASSWORD=' /data/.env > /data/.env.tmp || true
    echo "TERMINAL_PASSWORD=$PW" >> /data/.env.tmp
    cat /data/.env.tmp > /data/.env && rm -f /data/.env.tmp
    echo "──────────────────────────────────────────────────────────────"
    echo " EAIR first start: your terminal password is:  $PW"
    echo " It is saved in data/.env (TERMINAL_PASSWORD). Change it there"
    echo " any time and restart. This message is shown only once."
    echo "──────────────────────────────────────────────────────────────"
fi

if [ "$(id -u)" = "0" ]; then
    chown -R app:app /data
    chmod 600 /data/.env
    exec setpriv --reuid=app --regid=app --init-groups "$@"
fi
exec "$@"

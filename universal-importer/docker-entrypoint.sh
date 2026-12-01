#!/bin/sh
# Minimal entrypoint: make the data directory writable, then exec the CMD.
set -eu

: "${UI_HOST:=0.0.0.0}"
export UI_HOST

mkdir -p /app/data

# Default to production WSGI serving when Docker supplies no CMD.
if [ "$#" -eq 0 ]; then
    set -- python wsgi.py
fi

echo "Universal Importer starting (UI_HOST=${UI_HOST}, port 5000)..."
exec "$@"

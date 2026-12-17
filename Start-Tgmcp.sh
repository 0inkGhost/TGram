#!/bin/sh
set -eu
root=$(CDPATH= cd "$(dirname "$0")" && pwd)
if [ ! -x "$root/.venv/bin/python" ]; then
    echo "Run sh Setup-Tgmcp.sh first." >&2
    exit 1
fi
echo "Start only after any previous Telegram MCP process has been stopped by its owner."
cd "$root"
exec "$root/.venv/bin/python" -I -m tgmcp serve --open-dashboard "$@"

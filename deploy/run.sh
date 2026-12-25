#!/bin/sh
# Launch wxpush under a process supervisor (Supervisor / supervisord).
# Loads $APP_DIR/.env (gitignored) so secrets stay out of the supervisor config file.
set -eu

APP_DIR="${WXPUSH_APP_DIR:-/opt/wxpush}"
ENV_FILE="${WXPUSH_ENV_FILE:-$APP_DIR/.env}"

if [ ! -r "$ENV_FILE" ]; then
    echo "wxpush: cannot read env file: $ENV_FILE" >&2
    exit 78
fi

# The env file must be shell-assignable: KEY=value lines, no spaces in values
# unless quoted. Secrets generated with `secrets.token_urlsafe` are safe.
set -a
. "$ENV_FILE"
set +a

cd "$APP_DIR"
exec "$APP_DIR/.venv/bin/python" -m server

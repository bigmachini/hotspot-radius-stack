#!/usr/bin/env sh
# Open psql on the stack's database (inside the postgres container). Extra arguments go to psql.
#   sh scripts/psql.sh
#   sh scripts/psql.sh -c '\dt'
set -eu
cd "$(dirname "$0")/.."
tty_flag=""; [ -t 0 ] || tty_flag="-T"
exec docker compose exec $tty_flag postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"' _ "$@"

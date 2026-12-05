#!/usr/bin/env sh
# Run psql against the external database in .env, using a throwaway postgres:16 client
# container (no psql needed on the host). Extra arguments go to psql.
#   sh scripts/psql.sh                                   # as DB_USER, on DB_NAME
#   sh scripts/psql.sh -f /sql/01-freeradius-schema.sql  # postgres/init/ is mounted at /sql
#   AS_USER=mumias sh scripts/psql.sh -d postgres        # as another (admin) user; asks for its password
# With DB_HOST=db-tunnel it starts the db-tunnel service and connects over the stack network;
# otherwise it uses the host network.
set -eu
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a

net="host"; host=$DB_HOST
if [ "$DB_HOST" = "host.docker.internal" ]; then
  host=127.0.0.1                        # the client container uses the host network
elif [ "$DB_HOST" = "db-tunnel" ]; then
  net="hotspot_backend"                 # the stack's network (compose project "hotspot")
  docker compose up -d db-tunnel >/dev/null
  sleep 2
fi

user=${AS_USER:-${DB_USER:-radius}}
pass_env=""
if [ -z "${AS_USER:-}" ]; then export PGPASSWORD="$DB_PASSWORD"; pass_env="-e PGPASSWORD"; fi
tty_flag=""; [ -t 0 ] && tty_flag="-t"

# shellcheck disable=SC2086
exec docker run --rm -i $tty_flag --network "$net" \
  -v "$PWD/postgres/init:/sql:ro" \
  -e PGHOST="$host" -e PGPORT="${DB_PORT:-5432}" \
  -e PGDATABASE="${DB_NAME:-radius}" -e PGUSER="$user" $pass_env \
  -e PGSSLMODE="${DB_SSLMODE:-prefer}" \
  postgres:16-alpine psql -v ON_ERROR_STOP=1 "$@"

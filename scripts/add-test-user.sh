#!/usr/bin/env sh
# Create a throwaway RADIUS user for testing:  ./scripts/add-test-user.sh <username> <password> [plan_1hr]
set -eu
u=${1:?username}; p=${2:?password}; g=${3:-plan_1hr}
cd "$(dirname "$0")/.."
docker compose exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v u="$1" -v p="$2" -v g="$3"' _ "$u" "$p" "$g" <<'SQL'
INSERT INTO radcheck (username, attribute, op, value) VALUES (:'u', 'Cleartext-Password', ':=', :'p');
INSERT INTO radusergroup (username, groupname, priority) VALUES (:'u', :'g', 1);
SQL
echo "Added $u in $g"

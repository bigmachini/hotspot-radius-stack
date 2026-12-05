#!/usr/bin/env sh
# Load the FreeRADIUS schema (radcheck, radreply, radusergroup, radgroupreply, radgroupcheck,
# radacct, radpostauth, nas, nasreload) into the external database. Safe to run again.
#   sh scripts/init-db.sh                 # schema only
#   sh scripts/init-db.sh --sample-plans  # also the example plan_1hr/24hr/7day groups (run once)
set -eu
cd "$(dirname "$0")/.."
sh scripts/psql.sh -f /sql/01-freeradius-schema.sql
if [ "${1:-}" = "--sample-plans" ]; then
  sh scripts/psql.sh -f /sql/02-sample-plans.sql
fi
echo "RADIUS schema loaded. Django creates its own tables when the backend starts."

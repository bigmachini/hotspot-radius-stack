#!/usr/bin/env sh
# Send a RADIUS Disconnect or CoA to a MikroTik over the WireGuard tunnel.
#
#   ./scripts/coa.sh disconnect <username> <router_tunnel_ip>
#   ./scripts/coa.sh rate       <username> <router_tunnel_ip> "2M/5M"
#
# The router must have:  /radius incoming set accept=yes port=3799
set -eu
action=${1:?action: disconnect|rate}
user=${2:?username}
nas=${3:?router tunnel IP, e.g. 10.13.13.2}
cd "$(dirname "$0")/.."

case "$action" in
  disconnect)
    printf 'User-Name = "%s"\n' "$user" |
      docker compose exec -T freeradius sh -c "radclient -x $nas:3799 disconnect \"\$RADIUS_SECRET\""
    ;;
  rate)
    rate=${4:?rate, e.g. 2M/5M}
    printf 'User-Name = "%s"\nMikrotik-Rate-Limit = "%s"\n' "$user" "$rate" |
      docker compose exec -T freeradius sh -c "radclient -x $nas:3799 coa \"\$RADIUS_SECRET\""
    ;;
  *) echo "unknown action: $action" >&2; exit 1 ;;
esac

#!/bin/sh
set -e
# Wait for the external database (up to DB_WAIT_SECONDS, default 120) instead of crash-looping.
python - <<'WAIT'
import os, sys, time
import django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()
from django.db import connection
deadline = time.time() + int(os.environ.get("DB_WAIT_SECONDS", "120"))
while True:
    try:
        connection.ensure_connection()
        print("Database is reachable.", flush=True)
        break
    except Exception as exc:
        if time.time() > deadline:
            print(f"Database still unreachable, giving up: {exc}", file=sys.stderr, flush=True)
            sys.exit(1)
        print(f"Waiting for database: {exc}", flush=True)
        connection.close()
        time.sleep(3)
WAIT
# Only the web container runs migrations and collects static files.
if [ "${RUN_MIGRATIONS:-0}" = "1" ]; then
  python manage.py migrate --noinput
  python manage.py collectstatic --noinput
fi
exec "$@"

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

MikroTik Hotspot billing paid by M-Pesa: Docker Compose stack of FreeRADIUS 3.2, PostgreSQL 16, Django 5.2, Celery and Redis, sized for a 1–2 GB VPS. WireGuard (wg-easy) and nginx run on the host, not in the stack. `README.md` covers deployment, WireGuard and RouterOS setup.

## Commands

All services need `.env` (copy `.env.example`). Compose refuses to start without `POSTGRES_PASSWORD`, `WG_HOST_IP`, `WG_SUBNET` and `RADIUS_SECRET`. `sh scripts/psql.sh` opens psql in the postgres container.

```bash
docker compose up -d --build
docker compose up -d --build backend worker      # after any change under backend/
docker compose logs -f backend worker
docker compose exec backend python manage.py <command>

# FreeRADIUS: test login, and full debug output
sh scripts/add-test-user.sh testuser testpass plan_1hr
docker compose exec freeradius sh -c 'radtest testuser testpass 127.0.0.1 0 "$RADIUS_SECRET"'
docker compose stop freeradius && docker compose run --rm freeradius -X

# CoA / Disconnect by hand
sh scripts/coa.sh disconnect <username> <router_tunnel_ip>
sh scripts/coa.sh rate <username> <router_tunnel_ip> 2M/5M
```

The backend image copies the source in (no bind mount), so files generated inside a running container are lost on rebuild. To write migrations into the repo, or to run code without rebuilding, mount `backend/` and bypass the entrypoint (`entrypoint.sh` is only made executable inside the image):

```bash
docker compose run --rm --entrypoint python -v "$PWD/backend:/app" backend manage.py makemigrations
```

The `backend` container runs `migrate` and `collectstatic` on start; `worker` shares the image and does neither.

Tests use Django's runner against the Postgres container (there is no linter configured):

```bash
docker compose run --rm --entrypoint python -v "$PWD/backend:/app" backend manage.py test
docker compose run --rm --entrypoint python -v "$PWD/backend:/app" backend manage.py test apps.portal
docker compose run --rm --entrypoint python -v "$PWD/backend:/app" backend manage.py test apps.portal.tests.SomeTestCase.test_name
```

`TEST_RUNNER` is `config.test_runner.UnmanagedTablesRunner`, which creates the RADIUS tables in the test database from the unmanaged models (so without the SQL file's indexes). The default cache is Redis; tests that rely on cache state such as PIN lockouts override `CACHES` with locmem. Some older tests still mock `sync_plan_group` / `activate_from_payment` from before the runner existed.

## Architecture

### One database, two owners

Django and FreeRADIUS share one PostgreSQL database with no sync layer. Django writes the RADIUS rows, FreeRADIUS reads them on each Access-Request and writes `radacct` / `radpostauth`.

- The RADIUS tables come from `postgres/init/*.sql`, which runs **only on an empty `pgdata` volume** (the schema file is idempotent if re-run by hand; the sample plans are not). `backend/apps/radius/models.py` maps them with `managed = False`, so Django migrations never create or alter them. A schema change needs both the SQL file and the model, plus manual SQL on existing deployments.
- `freeradius/` only overrides `clients.conf` and the `sql` module. There is one shared secret (`RADIUS_SECRET`) and one trusted subnet (`WG_SUBNET`) for all routers; the `nas` table is not read.

### How access is granted and ended

- **Plan → RADIUS group.** A `post_save` signal on `Plan` (`apps/plans/signals.py`) calls `sync_plan_group`, which deletes and rewrites all `radgroupreply` rows for `plan_<slug>`. Manual edits to those rows are lost on the next save, queryset `.update()` skips the sync, and renaming a slug leaves the old group behind. Migration `plans.0002_seed_sample_plans` creates matching `Plan` rows (`1hr`, `24hr`, `7day`) on an empty plans table and rewrites their groups.
- **Purchase.** `portal.views.buy` → `payments.services.start_payment` (STK push) → result arrives by callback (`payments.views.stk_callback`) or by the `reconcile_pending_payments` task → both go through `apply_result` → `customers.services.activate_from_payment` → `radius.services.provision_user`.
- `apply_result` and `activate_from_payment` must stay idempotent: Safaricom retries callbacks and the reconcile task can report the same payment. The callback view returns success even when processing raises. A success found by STK query has no M-Pesa receipt number.
- **Recognising customers.** `apps/portal/customer.py` sets a signed `hs_customer` cookie after payment success (`status` view), relogin or phone + PIN on `/me/`. Never identify customers from MAC/IP query parameters. Wrong PINs are limited per phone through the Redis cache. When the router sends a phone that isn't logged in to the portal (`link_login` present), `index` logs it in again by itself: by the cookie, or the page submits the phone + PIN saved in the browser's `localStorage` once (`auto=1`). An attempt is made at most once per `AUTO_LOGIN_GAP` per session, and a router refusal pauses it. A recognised customer with no active package is logged out: the cookie is cleared and the saved PIN removed.
- **Login.** The customer's phone (`2547XXXXXXXX`, via `customers/phone.py`) is the RADIUS username; a 4-digit PIN on the `Subscription` is the password (PINs issued before the change are 6 digits and still work until they expire). The browser is redirected to the router's `/login` with both, so the router's hotspot profile needs `http-pap`.
- **Renewal** marks the current subscription `superseded`, adds the new duration on top of the remaining time, switches to the new plan and issues a new PIN. `provision_user` replaces all of the user's RADIUS rows.
- **Ending** goes through `customers.services.end_subscription` (expiry, data cap, admin cancel). It removes the RADIUS login and disconnects live sessions only if the customer has no other active subscription.
- Expiry is also enforced by FreeRADIUS through the `Expiration` check attribute, so it works when the worker is down. Its value is written in Django's local time (`TZ`), which must match the FreeRADIUS container's.

### Sponsored minutes (`apps/ads`)

`/free/` lets a recognised customer with an active package watch a sponsor video; `ads.services.finish_view` (Postgres advisory lock per customer) checks the watch time, the package, the daily cap per customer and the budget, then adds the campaign's minutes to the active subscription (`provision_subscription` rewrites `Expiration`). The view then disconnects the phone's sessions and sends it to the router login, because the router fixes a session's length at login. `AdView` links the customer, subscription and `minutes_added`; sponsors only see totals. Poll answers (no longer asked) are only aggregated in `PollTally` and must never be linked to `AdView`. `FreeAccess` and `ads.tasks.end_expired_free_access` only clean up logins from the old free-WiFi flow. Uploaded videos go to `MEDIA_ROOT` (`./media` on the host, served by host nginx).

### Talking to routers

`apps/radius/coa.py` sends Disconnect / CoA (UDP 3799) with pyrad to the `nasipaddress` of each open `radacct` row, which is the router's WireGuard IP. pyrad only knows the attributes listed in `apps/radius/dictionary`; add any new one there first.

The portal matches a request to a `Router` row by name, which must equal the router's `/system identity` (passed in by `mikrotik/hotspot/login.html`).

### Background jobs and admin

The `worker` service runs Celery worker and beat in one process. The schedule is `CELERY_BEAT_SCHEDULE` in `config/settings.py`. `RADIUS_INTERIM_INTERVAL` sets both the interim update interval sent to routers and the stale-session cutoff (three intervals).

`apps/reports` has no tables of its own: its pages are proxy models registered in the Django admin. The admin uses django-unfold (pinned below 0.111, which needs Python 3.13): admin classes subclass `unfold.admin.ModelAdmin` / `TabularInline`, the sidebar and site title are `UNFOLD` in `config/settings.py`, and the dashboard is `apps/reports/dashboard.py` with `templates/admin/index.html`. A new admin page needs a sidebar entry there too. Admin tests (`apps/reports/tests`) need `collectstatic` first, because of the manifest storage.

## Constraints

- Only FreeRADIUS (on `WG_HOST_IP`), the backend and Postgres (both on `127.0.0.1`) publish ports. Every service stays on the `backend` network with no `network_mode`. Keep it that way.
- Containers have `mem_limit`s and Postgres, Redis and the RADIUS SQL pool are tuned for a small server. The SQL pool starts with 0 connections so FreeRADIUS boots while the database is down; `entrypoint.sh` waits for the database before Django starts.
- `BACKEND_PORT` must also be changed by hand in `nginx/hotspot.conf`.
- The portal domain is `wifi.kredoh.com` (in `.env.example`, `nginx/hotspot.conf` and `mikrotik/hotspot/*.html`). The router's hotspot `dns-name` is `login.kredoh.com` (`HOTSPOT_LOGIN_URL`). They must stay different: the router answers its dns-name itself, so using the portal domain there would hijack the portal for hotspot customers.
- Per the README, the host WireGuard/nginx setup, a real router and live Daraja calls are untested; check `payments/daraja.py` against current Daraja docs before going live.

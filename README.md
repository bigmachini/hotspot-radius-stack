# Hotspot billing stack (FreeRADIUS + PostgreSQL + Django)

Docker Compose stack for a MikroTik Hotspot paid by M-Pesa, sized for a 1 to 2 GB RAM VPS.

| Service | What it does | Exposed publicly |
|---|---|---|
| `freeradius` | FreeRADIUS 3.2.11 with `rlm_sql` on PostgreSQL. Auth `1812`, acct `1813` | Only on `WG_HOST_IP` (the host's WireGuard IP), so only through the tunnel |
| `backend` | Django 5.2 billing app: captive portal, M-Pesa STK push and callback, admin, reports | Through the host's nginx (`127.0.0.1:28000`) |
| `worker` | Celery worker + beat: payment reconciliation, expiring packages, data caps, disconnects, SMS | No |
| `redis` | Celery broker | No |

WireGuard, nginx and **PostgreSQL are not in this stack**: they run outside it, using your existing setup. Django and FreeRADIUS share one external PostgreSQL database (`DB_*` in `.env`). FreeRADIUS is published only on the host's WireGuard IP, and the containers reach routers' tunnel IPs through the host's routes. The worker uses that to send **CoA / Disconnect** requests to a router on UDP `3799` (to kick a user when the time runs out, or change their speed).

```
 MikroTik ──WireGuard──► host wg0 (WG_HOST_IP, e.g. 10.8.0.1)
                           ├─ :1812/:1813 udp ──► freeradius container ──► your PostgreSQL (DB_HOST)
                           └─ ◄── CoA/Disconnect :3799 from backend/worker (masqueraded to WG_HOST_IP)
 Customer phone ──HTTPS──► host nginx ──► 127.0.0.1:28000 (backend)
 Safaricom Daraja ──callback──► host nginx ──► backend
```

## 1. Deploy on the server

Works on Ubuntu 22.04/24.04 or Debian 12, on a server that already runs nginx and wg-easy (WireGuard) with `network_mode: host`, plus your own PostgreSQL. Prepare the database first (next section).

### External PostgreSQL (do this first)

The stack has no database of its own. Django and FreeRADIUS share one database on your PostgreSQL server. Give them a **dedicated database and user** (`radius`), not an existing app's user such as Odoo's. Use a password of letters and digits only (`openssl rand -hex 24`), because FreeRADIUS passes it on unquoted.

**Default: through Cloudflare Access (`db-tunnel`).** Your database is published as `pg.bigmachini.net` behind Cloudflare Access. The `db-tunnel` service runs `cloudflared access tcp` inside the stack and exposes the database as `db-tunnel:5432` on the stack's Docker network only (no published port). The host's own `cloudflared` on `127.0.0.1:6107` is not used, because containers can't reach the host's loopback. `.env` defaults: `DB_HOST=db-tunnel`, `DB_PORT=5432`, `DB_SSLMODE=disable` (the tunnel already encrypts).

If the Access application for `pg.bigmachini.net` requires a login, create a service token (Zero Trust > Access > Service Auth), add a **Service Auth** rule for it to the application's policy, and put it in `.env` as `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET`. A container can't do a browser login.

**1. Create the database and user** with an admin account, through the tunnel. `AS_USER` connects as that user and asks for its password. It needs the `CREATEROLE` and `CREATEDB` rights; if it doesn't have them, run the same SQL as the `postgres` superuser on the database server.

```bash
cp .env.example .env && nano .env                     # at least DB_PASSWORD (and the CF_ACCESS_* token if needed)
AS_USER=<admin user> sh scripts/psql.sh -d postgres \
  -c "CREATE USER radius WITH PASSWORD 'PASTE_DB_PASSWORD';" \
  -c "CREATE DATABASE radius OWNER radius;"
```

**2. Allow the `radius` user in the database server's `pg_hba.conf`** for the address the tunnel connects from (the same rule your Odoo user uses usually works, with `radius` as database and user), and reload PostgreSQL there.

*Alternative: Postgres on this same server* (`DB_HOST=host.docker.internal`, its port, `DB_SSLMODE=prefer`). The containers reach it through Docker's bridge from `DOCKER_SUBNET` (`172.30.50.0/24`):

```bash
sudo -u postgres psql -c "CREATE USER radius WITH PASSWORD 'PASTE_DB_PASSWORD';" -c "CREATE DATABASE radius OWNER radius;"
echo "host radius radius 172.30.50.0/24 scram-sha-256" | sudo tee -a "$(sudo -u postgres psql -tAc 'SHOW hba_file')"
sudo sed -i "s/^#\?listen_addresses.*/listen_addresses = '*'/" "$(sudo -u postgres psql -tAc 'SHOW config_file')"
sudo systemctl restart postgresql
sudo ufw allow from 172.30.50.0/24 to any port 5432 proto tcp   # only if ufw is active
```

*Alternative: Postgres reachable directly*: set `DB_HOST` to its address and `DB_SSLMODE=require`, and allow this server's public IP in its `pg_hba.conf` (`hostssl radius radius <this server IP>/32 scram-sha-256`) and firewall. The `db-tunnel` service then idles unused.

**3. Load the RADIUS tables.** `scripts/init-db.sh` runs `postgres/init/01-freeradius-schema.sql` as `DB_USER` with a throwaway `postgres:16` client container, so the host needs no `psql`. With `DB_HOST=db-tunnel` it starts `db-tunnel` first and connects over the stack network. It is safe to run again. `--sample-plans` also loads `02-sample-plans.sql` (example `plan_1hr`, `plan_24hr`, `plan_7day` groups), so use it only once:

```bash
sh scripts/init-db.sh --sample-plans
sh scripts/psql.sh -c '\dt'      # should list radacct, radcheck, radgroupreply, radusergroup, nas, ...
```

Django creates its own tables when the `backend` container starts, and it waits up to `DB_WAIT_SECONDS` (120) for the database instead of crash-looping. FreeRADIUS also starts without the database and connects when it can.

### Start the stack

```bash
# Install Docker
curl -fsSL https://get.docker.com | sh

# Copy this folder to the server, then:
cd hotspot-radius-stack
cp .env.example .env
nano .env        # set DOMAIN, WG_HOST_IP, WG_SUBNET, DB_*, RADIUS_SECRET,
                 # DJANGO_SECRET_KEY, MPESA_*, MPESA_CALLBACK_TOKEN
                 # openssl rand -base64 24   gives good random secrets

docker compose up -d --build
docker compose ps
docker compose exec backend python manage.py createsuperuser
```

Django runs its migrations automatically when the `backend` container starts. The admin is at `https://DOMAIN/admin/`.

Before starting, point an A record for `DOMAIN` at the server. On the cloud provider's firewall (and `ufw` if you use it) open only **22/tcp, 80/tcp, 443/tcp** and your WireGuard port (usually 51820/udp). Ports 28000, 1812 and 1813 stay closed to the internet: the backend is bound to `127.0.0.1`, and FreeRADIUS to `WG_HOST_IP` only.

### HTTPS with your existing nginx

The stack has no web server of its own. Your host's nginx terminates HTTPS and proxies to the backend on `127.0.0.1:28000` (`BACKEND_PORT` in `.env`). Static files are served by Django (WhiteNoise), so nginx only needs to proxy.

To use another port, set `BACKEND_PORT` in `.env` and change the `server 127.0.0.1:28000;` line in `nginx/hotspot.conf` to the same port. nginx can't read `.env`, so the two must be kept in step by hand.

```bash
sudo cp nginx/hotspot.conf /etc/nginx/sites-available/hotspot.conf
# server_name is already hotspot.bigmachini.net
sudo ln -s /etc/nginx/sites-available/hotspot.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo apt install -y certbot python3-certbot-nginx   # if certbot is not installed yet
sudo certbot --nginx -d hotspot.bigmachini.net                 # gets the certificate and adds the 443 server block
```

`certbot --nginx` adds the HTTPS server and the HTTP-to-HTTPS redirect for you. Daraja callbacks need a valid certificate, so test `https://hotspot.bigmachini.net/admin/` before you set up M-Pesa.

### Quick test

```bash
sh scripts/add-test-user.sh testuser testpass plan_1hr
docker compose exec freeradius sh -c 'radtest testuser testpass 127.0.0.1 0 "$RADIUS_SECRET"'
# Expect Access-Accept with Mikrotik-Rate-Limit = "2M/5M" and Session-Timeout = 3600
```

For full debug output, stop the service and run it in the foreground:
`docker compose stop freeradius && docker compose run --rm freeradius -X`

## 2. The Django billing app

Code is in `backend/`. Django and FreeRADIUS share one PostgreSQL database: Django has its own tables, and reads and writes the RADIUS tables through unmanaged models (`apps/radius/models.py`). There is no sync layer.

| App | What it holds |
|---|---|
| `plans` | Packages (price, minutes, data cap, speed). Saving a plan writes its RADIUS group `plan_<slug>` to `radgroupreply` |
| `customers` | Customers (phone number = RADIUS username) and subscriptions (start, expiry, PIN, status) |
| `payments` | Daraja client (`daraja.py`), STK push, callback at `/mpesa/callback/<token>/`, raw callbacks stored for audits, SMS receipts |
| `radius` | Unmanaged models over `radcheck`, `radreply`, `radusergroup`, `radgroupreply`, `radacct`, `radpostauth`, plus CoA/Disconnect (`coa.py`) |
| `routers` | Each MikroTik site, its WireGuard peer label and tunnel IP |
| `portal` | Captive portal: pick a plan, pay, wait page, then automatic login on the router. "Already paid?" log-in with phone + PIN |
| `reports` | Admin pages: sales by day, plan and site, and who is online now (with a Disconnect action) |

**Payment flow:** the router's login page redirects to the portal. The customer picks a plan and enters their number, Django sends the STK push, and the wait page polls. When Safaricom calls back with success, Django creates the subscription, writes `radcheck` (password + `Expiration`) and `radusergroup` (plan), and sends the browser back to the router's `/login` with the phone and PIN. The router asks FreeRADIUS, which accepts and replies with the plan's speed, data cap and the time remaining.

Buying again while time is left adds the new time on top and switches to the new plan.

**Background jobs (Celery beat):**

| Every | Job |
|---|---|
| 1 min | Ask Daraja about STK pushes with no callback yet; give up after 15 min |
| 1 min | Expire finished packages, remove the RADIUS login, disconnect live sessions |
| 2 min | End packages whose data cap is used up (from `radacct`) and disconnect them |
| 15 min | Close `radacct` sessions the router stopped updating |

FreeRADIUS also refuses logins after `Expiration` and caps `Session-Timeout` to the time left, so access ends on time even if the worker is down.

**First setup in the admin:**
1. **Routers**: add each site. `Name` must equal the router's `/system identity`, and `Tunnel IP` its WireGuard address.
2. **Plans**: add your packages. Speed is upload/download, e.g. `2M/5M`.
3. Test with the Daraja sandbox (`MPESA_ENV=sandbox`, shortcode `174379` and the sandbox passkey from the Daraja portal), then switch to production credentials.

**Before going live**, check `apps/payments/daraja.py` against the current Daraja docs, and set `MPESA_TRANSACTION_TYPE=CustomerBuyGoodsOnline` plus `MPESA_PARTY_B` if you use a till rather than a paybill. SMS receipts are off until you set `SMS_PROVIDER=africastalking` and its keys.

To run Django commands: `docker compose exec backend python manage.py <command>`. After changing models: `makemigrations`, then rebuild with `docker compose up -d --build backend worker`.

### CoA / Disconnect by hand

```bash
sh scripts/coa.sh disconnect 254712345678 10.8.0.2      # kick the user off router1
sh scripts/coa.sh rate       254712345678 10.8.0.2 2M/5M # change speed live
```

Django does the same through `apps/radius/coa.py`, and from the admin with **Reports → Online now → Disconnect selected sessions**.

## 3. WireGuard (wg-easy on the host)

The stack uses your existing **wg-easy** server. It runs with `network_mode: host`, so its `wg0` interface and the server address `10.8.0.1` are on the host itself. Set these in `.env`:

- `WG_HOST_IP=10.8.0.1`: wg-easy's server address (`ip -4 addr show wg0`). FreeRADIUS listens only on this IP, and routers use it as their RADIUS server.
- `WG_SUBNET=10.8.0.0/24`: the wg-easy client range. FreeRADIUS answers only requests from it.

**Let FreeRADIUS start even before wg0 is up.** wg-easy and this stack both start with Docker at boot, in no fixed order. If FreeRADIUS starts first, Docker can't bind to `10.8.0.1` yet and the container fails with "cannot assign requested address". Allowing binds to an address the host doesn't have yet fixes that for good:

```bash
echo 'net.ipv4.ip_nonlocal_bind=1' | sudo tee /etc/sysctl.d/99-hotspot.conf
sudo sysctl --system
```

If you skip this, run `docker compose up -d freeradius` after wg-easy is up.

**Addresses and NAT.** wg-easy's `PostUp` only masquerades traffic from `10.8.0.0/24` that leaves through `eth0` (to the internet). RADIUS from a router to `10.8.0.1` stays on the host, and Docker forwards it to FreeRADIUS with DNAT, so FreeRADIUS sees the router's real `10.8.0.x` address. `radacct.nasipaddress` matches the router's tunnel IP in the Django admin.

**CoA / Disconnect** from the backend and worker to a router's `10.8.0.x` leaves the Docker bridge, goes through the host's route to `wg0`, and Docker's masquerade rule makes its source `10.8.0.1`, the address the router trusts as its RADIUS server. wg-easy's `PostUp` already accepts forwarding to and from `wg0`, so no extra rules are needed. If CoA doesn't arrive, check that `sysctl net.ipv4.ip_forward` is `1`, and that nothing else drops forwarded traffic, e.g. with `sudo iptables -I DOCKER-USER -o wg0 -j ACCEPT`.

### Add a MikroTik as a wg-easy client

1. Open the wg-easy web page, click **New Client**, and name it after the router, e.g. `shop1`.
2. Note the IP wg-easy gives it (e.g. `10.8.0.2`). That is the router's tunnel IP, `<ROUTER_TUNNEL_IP>` below.
3. Download its config file. You need these values from it: `PrivateKey` and `Address` under `[Interface]`, and `PublicKey`, `PresharedKey` and `Endpoint` under `[Peer]`.

wg-easy writes `AllowedIPs = 0.0.0.0/0` in the client file, which would send all the router's traffic into the tunnel. Don't copy that. The router only needs `10.8.0.0/24`, as in section 4.

Then add the router in the Django admin with the same tunnel IP.

## 4. MikroTik side

WireGuard needs RouterOS 7. Your RB951Ui-2HnD is already on 7.x.

Replace everything in `< >` with the values from the wg-easy client file (section 3). `<WG_HOST_IP>` is `10.8.0.1`.

```
# WireGuard tunnel to the cloud (values from the wg-easy client file)
/interface wireguard add name=wg-cloud listen-port=13231 private-key="<[Interface] PrivateKey>"
/interface wireguard peers add interface=wg-cloud public-key="<[Peer] PublicKey>" \
    preshared-key="<[Peer] PresharedKey>" \
    endpoint-address=vpn.bigmachini.net endpoint-port=51820 \
    allowed-address=10.8.0.0/24 persistent-keepalive=25s
/ip address add address=<ROUTER_TUNNEL_IP>/24 interface=wg-cloud

# RADIUS server over the tunnel
/radius add service=hotspot address=<WG_HOST_IP> secret="<RADIUS_SECRET>" \
    src-address=<ROUTER_TUNNEL_IP> authentication-port=1812 accounting-port=1813 timeout=3s

# Accept CoA / Disconnect from the cloud
/radius incoming set accept=yes port=3799
/ip firewall filter add chain=input in-interface=wg-cloud protocol=udp dst-port=3799 \
    src-address=<WG_HOST_IP> action=accept comment="RADIUS CoA from cloud" place-before=0

# Hotspot uses RADIUS (use your hotspot profile name)
# http-pap is needed: the portal logs the customer in by sending them to /login?username=..&password=..
/ip hotspot profile set [find name=hsprof1] use-radius=yes radius-accounting=yes \
    radius-interim-update=5m login-by=http-pap,http-chap
# One device per package at a time
/ip hotspot user profile set [find name=default] shared-users=1
# The portal matches the router by this name (Router "Name" in the Django admin)
/system identity set name=Shop1

# Let customers reach the payment portal before they log in
/ip hotspot walled-garden add dst-host=hotspot.bigmachini.net
# The router has no hotspot yet (checked 2026-12-05). Run this after creating it with /ip hotspot setup.
```

Then upload `mikrotik/hotspot/login.html` to the router's `hotspot/` folder (Winbox **Files**, drag and drop), replacing the default one. It already points to `https://hotspot.bigmachini.net`. It sends customers to the portal with the router's login link, their MAC and IP.

Check it: `/interface wireguard peers print` should show a recent `last-handshake`, `/ping <WG_HOST_IP>` should answer, and `/radius monitor 0` shows requests and accepts.

`src-address=<ROUTER_TUNNEL_IP>` matters. FreeRADIUS only accepts requests from `WG_SUBNET`, so the router must send RADIUS from its tunnel IP. Each router needs its own tunnel IP in both places.

## Notes

- **Secrets**: only `.env.example` is included, with placeholders. Keep `.env` out of git (see `.gitignore`).
- **Backups**: back up your external database as usual, e.g. `sudo -u postgres pg_dump radius | gzip > radius-$(date +%F).sql.gz`. Your WireGuard keys live in `/etc/wireguard/` on the host, so back that up with the server.
- **Housekeeping**: `radacct` and `radpostauth` grow every day. Delete or archive old rows monthly.
- **IPv6**: the FreeRADIUS image's IPv6 listeners are removed at build time because Docker networks are IPv4-only by default.
- **Callback security**: the callback URL has a secret token. You can also allow only Safaricom's published callback IPs on that path in `nginx/hotspot.conf` (an example is commented out there).
- **Memory**: in testing the whole stack used about 400 MB, so a 1 GB VPS is enough to start. Add 1 GB of swap as a safety margin.
- **Database user**: FreeRADIUS and Django share one Postgres user (`DB_USER`). For production, give FreeRADIUS its own user with access to the RADIUS tables only.
- **Tested** in Docker: PAP login against SQL (Accept with plan attributes, Reject on wrong password), accounting rows in `radacct`, `radpostauth` logging, and sending a Disconnect-Request. For Django: migrations, every admin page, the portal pages, a simulated M-Pesa callback (with a wrong token refused and a duplicate ignored), the resulting login accepted by FreeRADIUS with the plan's speed, data cap and `Session-Timeout`, and the expiry and data-cap jobs. Not tested: the host WireGuard and nginx setup, a real router, and live Daraja calls (the STK push was mocked).

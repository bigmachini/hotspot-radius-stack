# Hotspot billing stack (FreeRADIUS + PostgreSQL + Django)

Docker Compose stack for a MikroTik Hotspot paid by M-Pesa, sized for a 1 to 2 GB RAM VPS.

| Service | What it does | Exposed publicly |
|---|---|---|
| `freeradius` | FreeRADIUS 3.2.11 with `rlm_sql` on PostgreSQL. Auth `1812`, acct `1813` | Only on `WG_HOST_IP` (the host's WireGuard IP), so only through the tunnel |
| `postgres` | PostgreSQL 16 with the standard FreeRADIUS schema (`radcheck`, `radreply`, `radusergroup`, `radgroupreply`, `radacct`, `radpostauth`, `nas`), loaded automatically on first start | No. Host-only on `127.0.0.1:25432` for admin tools |
| `backend` | Django 5.2 billing app: captive portal, M-Pesa STK push and callback, admin, reports | Through the host's nginx (`127.0.0.1:28000`) |
| `worker` | Celery worker + beat: payment reconciliation, expiring packages, data caps, disconnects, SMS | No |
| `redis` | Celery broker | No |

WireGuard and nginx are **not** in this stack: they run on the host, using your existing setup. PostgreSQL **is** in the stack; every service is on one Docker network and reaches it as `postgres:5432`. FreeRADIUS is published only on the host's WireGuard IP, and the containers reach routers' tunnel IPs through the host's routes. The worker uses that to send **CoA / Disconnect** requests to a router on UDP `3799` (to kick a user when the time runs out, or change their speed).

```
 MikroTik ──WireGuard──► host wg0 (WG_HOST_IP, e.g. 10.8.0.1)
                           ├─ :1812/:1813 udp ──► freeradius container ──► postgres container
                           └─ ◄── CoA/Disconnect :3799 from backend/worker (masqueraded to WG_HOST_IP)
 Customer phone ──HTTPS──► host nginx ──► 127.0.0.1:28000 (backend)
 Safaricom Daraja ──callback──► host nginx ──► backend
```

## 1. Deploy on the server

Works on Ubuntu 22.04/24.04 or Debian 12, on a server that already runs nginx and wg-easy (WireGuard) with `network_mode: host`.

### Start the stack

```bash
# Install Docker
curl -fsSL https://get.docker.com | sh

# Copy this folder to the server, then:
cd hotspot-radius-stack
cp .env.example .env
nano .env        # set DOMAIN, WG_HOST_IP, WG_SUBNET, POSTGRES_PASSWORD, RADIUS_SECRET,
                 # DJANGO_SECRET_KEY, MPESA_*, MPESA_CALLBACK_TOKEN
                 # openssl rand -base64 24   gives good random secrets

docker compose down --remove-orphans   # clears containers from older versions of this stack
docker compose up -d --build
docker compose ps                      # postgres should be "healthy"
docker compose logs --tail=30 backend  # "Database is reachable.", then migrations
docker compose exec backend python manage.py createsuperuser
```

Postgres runs everything in `postgres/init/` **only on the first start** (empty `pgdata` volume): the FreeRADIUS schema and the example plan groups (`plan_1hr`, `plan_24hr`, `plan_7day`). Django runs its migrations automatically when the `backend` container starts, after waiting for the database. Open psql with `sh scripts/psql.sh`, or from the host at `127.0.0.1:25432` (`POSTGRES_HOST_PORT`). The admin is at `https://DOMAIN/admin/`.

Before starting, point an A record for `DOMAIN` at the server. On the cloud provider's firewall (and `ufw` if you use it) open only **22/tcp, 80/tcp, 443/tcp** and your WireGuard port (usually 51820/udp). Ports 28000, 1812 and 1813 stay closed to the internet: the backend is bound to `127.0.0.1`, and FreeRADIUS to `WG_HOST_IP` only.

### HTTPS with your existing nginx

The stack has no web server of its own. Your host's nginx terminates HTTPS and proxies to the backend on `127.0.0.1:28000` (`BACKEND_PORT` in `.env`). Static files are served by Django (WhiteNoise), so nginx only needs to proxy.

To use another port, set `BACKEND_PORT` in `.env` and change the `server 127.0.0.1:28000;` line in `nginx/hotspot.conf` to the same port. nginx can't read `.env`, so the two must be kept in step by hand.

```bash
sudo cp nginx/hotspot.conf /etc/nginx/sites-available/hotspot.conf
# server_name is already wifi.kredoh.com
sudo ln -s /etc/nginx/sites-available/hotspot.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo apt install -y certbot python3-certbot-nginx   # if certbot is not installed yet
sudo certbot --nginx -d wifi.kredoh.com                 # gets the certificate and adds the 443 server block
```

`certbot --nginx` adds the HTTPS server and the HTTP-to-HTTPS redirect for you. Daraja callbacks need a valid certificate, so test `https://wifi.kredoh.com/admin/` before you set up M-Pesa.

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
| `portal` | Captive portal: pick a plan, pay, wait page, then automatic login on the router. "Already paid?" log-in with phone + PIN. `/me/` shows time and data left: a browser that paid, or entered phone + PIN once, is remembered by a signed cookie (90 days) and can top up or connect without the PIN. MAC/IP from the router are never trusted for this |
| `ads` | Sponsored minutes: sponsors, campaigns, ad views (linked to the customer and package they added time to). See [Sponsored minutes](#sponsored-minutes) |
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
| 1 min | Remove expired free (sponsored) logins and disconnect them |
| daily 03:30 | Delete ad views older than `AD_VIEW_RETENTION_DAYS` |

FreeRADIUS also refuses logins after `Expiration` and caps `Session-Timeout` to the time left, so access ends on time even if the worker is down.

On a fresh database, migrations add three starter packages: **1 Hour (KES 10, 2M/5M)**, **24 Hours (KES 50, 3M/8M)** and **7 Days (KES 250, 3M/10M)**. Edit prices, speeds and names in **Admin → Plans**, or untick *Is active* to hide one. With no active plans, the portal shows "No packages available".

**First setup in the admin:**
1. **Routers**: add each site. `Name` must equal the router's `/system identity` (capitals don't matter), and `Tunnel IP` its WireGuard address. If the name didn't match when a customer paid, the router is filled in from the tunnel IP within 5 minutes of them getting online. For older purchases: `docker compose exec backend python manage.py fill_routers` (`--dry-run` to look first).
2. **Plans**: add your packages. Speed is upload/download, e.g. `2M/5M`. *Devices* is how many can be online with one login at the same time; each router counts its own.
3. **Site managers** (optional): people who see only their own sites. In **Staff → Users**, add a user, tick *Staff status* (not *Superuser*) and add them to the *Site manager* group. Then on each of their routers, add them under *Managers*. They see that router's payments, customers, subscriptions, SMS messages, online phones and sales totals, view only. The rules are in `apps/routers/access.py` (`MANAGER_ACTIONS` lists any admin actions they may run). Every staff user who isn't a superuser is limited this way, so one without routers sees no sales data.
3. Test with the Daraja sandbox (`MPESA_ENV=sandbox`, shortcode `174379` and the sandbox passkey from the Daraja portal), then switch to production credentials.

**Before going live**, check `apps/payments/daraja.py` against the current Daraja docs, and set `MPESA_TRANSACTION_TYPE=CustomerBuyGoodsOnline` plus `MPESA_PARTY_B` if you use a till rather than a paybill. SMS receipts are off until you set `SMS_PROVIDER` (`bongasms` or `africastalking`) and its keys in `.env`. The admin's SMS messages page shows what was sent and, with BongaSMS, delivered. It shows each message with the customer's PIN, so only give staff its "view" permission if they may see PINs. To check the settings with one real SMS: `docker compose exec backend python manage.py send_test_sms 0712345678` (`--service-id N` tries another BongaSMS service ID). BongaSMS's send address is plain http, so the API key, secret and PINs travel unencrypted; set `BONGA_SEND_URL=https://app.bongasms.co.ke/api/send-sms-v1` once their https address works.

**PINs** are 4 digits. PINs issued before that change (6 digits) still work until their package ends. Five wrong PINs for one phone number on the 'Already paid?' form lock that number out for 15 minutes.

To run the tests: `docker compose exec backend python manage.py test apps`.

To run Django commands: `docker compose exec backend python manage.py <command>`. After changing models: `makemigrations`, then rebuild with `docker compose up -d --build backend worker`.

### CoA / Disconnect by hand

```bash
sh scripts/coa.sh disconnect 254712345678 10.8.0.2      # kick the user off router1
sh scripts/coa.sh rate       254712345678 10.8.0.2 2M/5M # change speed live
```

Django does the same through `apps/radius/coa.py`, and from the admin with **Reports → Online now → Disconnect selected sessions**.

### Sponsored minutes

A customer the portal recognises (the "My package" cookie, set after paying or with phone + PIN) who has an active package can watch a sponsor video of up to 30 seconds and get the campaign's minutes (20 by default) added to that package. The offer shows on the bundles page and on **My package**, only when a campaign is available for that customer and site. Visitors without an active package are not offered ads. Only time is added, never data.

**Flow:** `/free/` consent screen (sponsor, "Sponsored by" label) → `/free/start/` records the start time on the server → `/free/watch/` plays the video with no controls or seeking → `/free/finish/`. The server checks that the view belongs to this browser session and customer, that the video's length has passed since the start, that the package is still active, the customer's daily cap and the campaign's budget. It then marks the view completed, moves the package's end time on and rewrites its RADIUS `Expiration`. The router fixed the live session's length at login, so the phone's open sessions are disconnected and the browser is sent to the router's `/login` with the phone and PIN, landing on **My package**. Off the WiFi the time is just added. If anything fails the customer sees a short message.

**Tracking:** each ad view is linked to the customer and the subscription it extended, with the minutes added (**Ad views** in the admin; also listed on the customer's page). Sponsors are only ever given totals.

**Choosing the ad:** active, in-date campaigns with an uploaded video of 30 s or less of active sponsors that target this site (no sites selected = every site), with at least one view's price left in the budget, and that this customer has not completed within `AD_REPEAT_COOLDOWN_DAYS` (0 = never again). The one with the most budget left wins (random on a tie). An *exclusive* campaign hides the others at its sites while it has budget. If nothing is eligible, only M-Pesa is offered.

**Settings** (`.env`):

| Setting | Default | Meaning |
|---|---|---|
| `AD_DEVICE_HASH_KEY` | `DJANGO_SECRET_KEY` | Secret for the MAC hash kept on each ad view. Set your own (`openssl rand -hex 32`) |
| `AD_VIEWS_PER_CUSTOMER_PER_DAY` | 2 | Completed ads per customer per day (local time). Falls back to the old `FREE_SESSIONS_PER_DEVICE_PER_DAY` |
| `AD_REPEAT_COOLDOWN_DAYS` | 7 | Days before the same campaign is shown to a customer again; 0 = never |
| `AD_MAX_VIDEO_SECONDS` | 30 | Videos longer than this (plus 1 s for encoder rounding) are refused in the admin and never shown |
| `AD_VIDEO_WARN_MB` | 5 | Uploads above this size are accepted with a warning |
| `AD_VIEW_RETENTION_DAYS` | 60 | Ad view rows are deleted after this |
| `AD_SITE_HOURLY_THRESHOLD` | 60 | Completed views per site per hour; views above it are flagged and not billed |
| `SERVE_MEDIA` | `DJANGO_DEBUG` | Let Django serve `/media/` (development only) |

**Video files.** Uploads are stored in `media/ads/` in the stack folder (bind-mounted into the backend at `/app/media`). Before the first upload create the folder for the container's user: `sudo install -d -o 1000 -g 1000 media` in the stack folder. nginx serves `/media/` itself (it handles the Range requests phones need for video): set the `alias` path in `nginx/hotspot.conf` to your stack folder, copy the file to `/etc/nginx/sites-available/` again and `sudo nginx -t && sudo systemctl reload nginx`. Uploads up to 50 MB pass nginx, but keep ads short and small (about 30 s, H.264 MP4, a few MB) because customers load them over the hotspot. For local development set `DJANGO_DEBUG=true` or `SERVE_MEDIA=true`.

**Video length check.** When a video is uploaded, Django reads its length from the MP4 header (pure Python, no ffmpeg) and refuses it if it is longer than `AD_MAX_VIDEO_SECONDS`: "Video must be 30 seconds or shorter. This one is 6 min 12 s; trim it first." Only `.mp4`, `.m4v` and `.mov` are accepted, and a file whose length can't be read is refused. The length and size are shown on the campaign page and list. Video links are no longer accepted, because their length can't be checked: campaigns need an uploaded video. To trim a video to 30 s: `ffmpeg -ss 0 -t 30 -i in.mp4 -vf scale=-2:480 -c:v libx264 -crf 28 -preset slow -c:a aac -b:a 96k -movflags +faststart ad.mp4`. Videos uploaded before this check have no length recorded and are not shown; upload them again.

On the watch page, if the video can't load the customer sees "The ad couldn't load" with *Try again* and the M-Pesa option (no free minutes for an ad that didn't play). If the browser blocks autoplay (some phones, the Mac and iPhone login window) a *Tap to play* button covers the video. The server's start time is still what decides when the free minutes are given.

**Create a campaign** (Admin → Sponsored WiFi):
1. **Sponsors** → add the sponsor (name, contact, kind: political, brand, NGO or county).
2. **Campaigns** → add: sponsor, title, optional "Sponsored by" label, video upload, budget and price per view in KES, free minutes, start and optional end, and sites (none = all). Save.
3. The campaign page shows completed views, unique devices, completion rate (completed / started), flagged views, spend and remaining budget.

Spend counts completed views that are not flagged. Budget is checked when a view finishes, under a lock, so it is not overspent; a customer who was watching when the budget ran out is told so and offered M-Pesa.

**Privacy:**
- The raw MAC is never stored by the ads app: devices are known only by `HMAC-SHA256(AD_DEVICE_HASH_KEY, MAC)`. While a free login is live (its minutes, then up to a minute for cleanup) the MAC is in `radcheck` as the `Calling-Station-Id` check, and the router reports it in `radacct` as for every login.
- Free logins are not linked to ad views. Polls are no longer asked; answers from earlier campaigns stay in the database as totals only (`PollTally`).
- Ad views are deleted after `AD_VIEW_RETENTION_DAYS`.
- The router's MAC parameter can be typed into a URL, so it is only used for caps and no-repeat, never to identify a customer, and the free login is bound to it on the RADIUS side.

Not tested: a real router (`http-pap` login with `Calling-Station-Id`, video playback on phones through the walled garden) and nginx serving `/media/`.

### Router monitoring, alerts and reports

Every 5 minutes the worker reads each active router over the VPN: whether it answers, processor, memory,
uptime, phones logged in and not, link on the ports in *Watch ports* (default `ether2`, the outdoor access
point), packet loss to 8.8.8.8 and the router's RADIUS counters. Results are in **Monitoring → Router checks**.

Alerts (**Monitoring → Alerts**), each sent once when it starts and again when it clears:

| Alert | When |
|---|---|
| Router offline | no answer for 10 minutes (critical, also by SMS if `ALERT_PHONES` is set) |
| Router restarted | its uptime went down |
| Port disconnected | a watched port without link on two checks running |
| Processor overloaded | above 85% on three checks running (15 minutes) |
| Internet losing packets | 20% or more on two checks running |
| Login server not answering | 3 or more RADIUS timeouts in 5 minutes |
| Many logins refused | 20 or more refused logins in 5 minutes |
| Usage not reaching the server | phones online but no accounting from the router for 15 minutes |

**Time given back for outages** (**Monitoring → Outages and time given back**). When a router answers again
after 10 minutes or more (last answered check to first answered check; drops less than 10 minutes apart
count as one; a stretch with no checks at all, e.g. the worker was down, is not an outage), the server waits
10 minutes and then adds the lost time to every paid package bought at that router that was running when it
went down: the part of the outage inside the package, at most the package's length. Packages that ended
during the outage are reopened. Customers who stayed logged in are credited too (an internet-line outage can leave the
session open with no internet). Data limits don't change. On their first portal visit afterwards,
credited customers see one line saying so ("power cut" when the router restarted). You get an email. If
every router that was up stopped answering at once, it's probably the server or VPN, so nothing is added:
you get an email, and **Give time back** in the admin adds it by hand. **Undo** takes one outage's time back.

At 07:00 a report of the last 24 hours is saved in **Monitoring → Daily and weekly reports** and emailed,
and on Mondays one of the last week with trends too. With `ANTHROPIC_API_KEY` set, Claude writes it from the
totals (no phone numbers, PINs or MACs are sent); without it, or if that fails, a plain summary goes out.

Settings in `.env`: `ALERT_EMAILS`, `EMAIL_HOST` and the other `EMAIL_*` values, optionally `ALERT_PHONES`
and `ANTHROPIC_API_KEY`, and the routers' REST login `MONITOR_ROUTER_USER` / `MONITOR_ROUTER_PASSWORD`.
Without that login, only "offline" works (the worker checks that WinBox, port 8291, answers).

On each router, a read-only login for the REST interface, reachable only from the server over the VPN:

```
/user group add name=monitor policy=read,test,rest-api
/user add name=monitor group=monitor password=CHOOSE-ONE
/ip service set www disabled=no
/ip firewall filter add chain=input action=accept protocol=tcp dst-port=80 src-address=10.8.0.1 \
    in-interface=wg-cloud comment="monitoring REST from the server" place-before=[find comment="defconf: drop all not coming from LAN"]
```

Check afterwards that the hotspot login page still opens for customers.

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
# One device per login, for logins without a package limit (packages send their own: Admin > Plans > Devices)
/ip hotspot user profile set [find name=default] shared-users=1
# The portal matches the router by this name (Router "Name" in the Django admin)
/system identity set name=Shop1

# Let customers reach the payment portal before they log in
/ip hotspot walled-garden add dst-host=wifi.kredoh.com
/ip hotspot walled-garden ip add dst-host=wifi.kredoh.com action=accept
# The router's own login page name (HOTSPOT_LOGIN_URL). It must NOT be the portal domain:
# the router answers its dns-name itself, which would hide the portal from customers.
/ip hotspot profile set [find name=hsprof1] dns-name=login.kredoh.com
# The router has no hotspot yet (checked 2026-12-05). Run this after creating it with /ip hotspot setup.
```

Then upload `mikrotik/hotspot/login.html`, `alogin.html` and `status.html` to the router's `hotspot/` folder (Winbox **Files**, drag and drop), replacing the default one. It already points to `https://wifi.kredoh.com`. It sends customers to the portal with the router's login link, their MAC and IP, and the error if the router refused a login, so the portal can explain it (for example, the package is in use on another phone).

Check it: `/interface wireguard peers print` should show a recent `last-handshake`, `/ping <WG_HOST_IP>` should answer, and `/radius monitor 0` shows requests and accepts.

`src-address=<ROUTER_TUNNEL_IP>` matters. FreeRADIUS only accepts requests from `WG_SUBNET`, so the router must send RADIUS from its tunnel IP. Each router needs its own tunnel IP in both places.

## Notes

- **Secrets**: only `.env.example` is included, with placeholders. Keep `.env` out of git (see `.gitignore`).
- **Backups**: `docker compose exec postgres pg_dump -U radius radius | gzip > radius-$(date +%F).sql.gz`. `docker compose down -v` deletes the database volume, so never add `-v` unless you mean it. Your WireGuard keys live in `/etc/wireguard/` on the host, so back that up with the server.
- **Housekeeping**: `radacct` and `radpostauth` grow every day. Delete or archive old rows monthly.
- **IPv6**: the FreeRADIUS image's IPv6 listeners are removed at build time because Docker networks are IPv4-only by default.
- **Callback security**: the callback URL has a secret token. You can also allow only Safaricom's published callback IPs on that path in `nginx/hotspot.conf` (an example is commented out there).
- **Memory**: in testing the whole stack used about 400 MB, so a 1 GB VPS is enough to start. Add 1 GB of swap as a safety margin.
- **Database user**: FreeRADIUS and Django share one Postgres user (`POSTGRES_USER`). For production, give FreeRADIUS its own user with access to the RADIUS tables only.
- **Tested** in Docker: PAP login against SQL (Accept with plan attributes, Reject on wrong password), accounting rows in `radacct`, `radpostauth` logging, and sending a Disconnect-Request. For Django: migrations, every admin page, the portal pages, a simulated M-Pesa callback (with a wrong token refused and a duplicate ignored), the resulting login accepted by FreeRADIUS with the plan's speed, data cap and `Session-Timeout`, and the expiry and data-cap jobs. Not tested: the host WireGuard and nginx setup, a real router, and live Daraja calls (the STK push was mocked).

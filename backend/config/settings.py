"""Settings come from environment variables (see ../.env.example)."""
import os
from datetime import timedelta
from pathlib import Path

import dj_database_url
from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name, default=None):
    return os.environ.get(name, default)


def env_bool(name, default=False):
    return env(name, str(default)).lower() in ("1", "true", "yes", "on")


SECRET_KEY = env("DJANGO_SECRET_KEY", "dev-only-insecure-key")
DEBUG = env_bool("DJANGO_DEBUG", False)
DOMAIN = env("DOMAIN", "localhost")
ALLOWED_HOSTS = [DOMAIN, "localhost", "127.0.0.1", "backend"]
CSRF_TRUSTED_ORIGINS = [f"https://{DOMAIN}"]
# Public portal address, used in SMS receipts.
PORTAL_URL = env("PORTAL_URL", f"https://{DOMAIN}").rstrip("/")

# Behind the host's nginx (TLS terminated there; it sets X-Forwarded-Proto)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

INSTALLED_APPS = [
    "unfold",  # admin theme, must come before django.contrib.admin
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "apps.radius",
    "apps.routers",
    "apps.plans",
    "apps.customers",
    "apps.payments",
    "apps.portal",
    "apps.reports",
    "apps.ads",
    "apps.monitoring",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.portal.context_processors.support",
            ],
        },
    },
]

# One PostgreSQL database shared with FreeRADIUS. Django's own tables live
# next to radcheck/radreply/radacct; the RADIUS tables are unmanaged models.
# The stack's postgres service. docker-compose.yml sets DB_* explicitly (DATABASE_URL, if set, overrides them).
if env("DATABASE_URL"):
    DATABASES = {"default": dj_database_url.parse(env("DATABASE_URL"), conn_max_age=60)}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "HOST": env("DB_HOST", "postgres"),
            "PORT": env("DB_PORT", "5432"),
            "NAME": env("DB_NAME", "radius"),
            "USER": env("DB_USER", "radius"),
            "PASSWORD": env("DB_PASSWORD", ""),
            "CONN_MAX_AGE": 60,
            "OPTIONS": {"sslmode": env("DB_SSLMODE", "prefer"), "connect_timeout": 5},
        }
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
# Creates the FreeRADIUS tables (unmanaged models) in the test database.
TEST_RUNNER = "config.test_runner.UnmanagedTablesRunner"
LANGUAGE_CODE = "en-us"
TIME_ZONE = env("TZ", "Africa/Nairobi")
USE_I18N = False
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]   # portal logo
# Uploaded ad videos. nginx serves /media/ from the host folder mounted here (README);
# SERVE_MEDIA=true makes Django serve it instead (development, or before nginx is set up).
MEDIA_URL = "/media/"
MEDIA_ROOT = Path(env("MEDIA_ROOT", str(BASE_DIR / "media")))
SERVE_MEDIA = env_bool("SERVE_MEDIA", DEBUG)
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
    # At DEBUG urllib3 logs request URLs, and BongaSMS delivery reports put the API key in theirs.
    "loggers": {"urllib3": {"level": "INFO"}},
}

# --- Celery ---
CELERY_BROKER_URL = env("REDIS_URL", "redis://redis:6379/0")

# Shared cache (Redis db 1), so the PIN-guess limit counts across all web workers.
CACHES = {"default": {"BACKEND": "django.core.cache.backends.redis.RedisCache",
                      "LOCATION": env("CACHE_URL", "redis://redis:6379/1")}}
CELERY_RESULT_BACKEND = None
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ACKS_LATE = True
CELERY_BEAT_SCHEDULE = {
    "expire-subscriptions": {
        "task": "apps.customers.tasks.expire_subscriptions",
        "schedule": 60.0,
    },
    "enforce-data-caps": {
        "task": "apps.customers.tasks.enforce_data_caps",
        "schedule": 120.0,
    },
    "reconcile-pending-payments": {
        "task": "apps.payments.tasks.reconcile_pending_payments",
        "schedule": 60.0,
    },
    "close-stale-radacct": {
        "task": "apps.radius.tasks.close_stale_sessions",
        "schedule": crontab(minute="*/15"),
    },
    "fetch-sms-delivery": {
        "task": "apps.payments.tasks.fetch_sms_delivery",
        "schedule": 300.0,
    },
    "fill-recent-routers": {
        "task": "apps.routers.tasks.fill_recent_routers",
        "schedule": 300.0,
    },
    "end-expired-free-access": {
        "task": "apps.ads.tasks.end_expired_free_access",
        "schedule": 60.0,
    },
    "check-routers": {
        "task": "apps.monitoring.tasks.check_routers",
        "schedule": 300.0,  # every 5 minutes; more often would load busy routers
    },
    "monitoring-reports": {
        "task": "apps.monitoring.tasks.send_reports",
        "schedule": crontab(hour=7, minute=0),  # Nairobi time (CELERY_TIMEZONE)
    },
    "purge-old-ad-views": {
        "task": "apps.ads.tasks.purge_old_ad_views",
        "schedule": crontab(hour=3, minute=30),
    },
}

# --- Router monitoring, alerts and reports (apps.monitoring) ---
def _list(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


MONITOR = {
    # Read-only REST login on each router (same on all). Empty: only check that the router answers.
    "ROUTER_USER": env("MONITOR_ROUTER_USER", ""),
    "ROUTER_PASSWORD": env("MONITOR_ROUTER_PASSWORD", ""),
    "ROUTER_PORT": int(env("MONITOR_ROUTER_PORT", "80")),  # plain http, inside the WireGuard tunnel
    "WINBOX_PORT": 8291,
    "PING_HOST": env("MONITOR_PING_HOST", "8.8.8.8"),
    # Where alerts and reports go. Empty: not sent (still listed in the admin).
    "ALERT_EMAILS": _list(env("ALERT_EMAILS", "")),
    "ALERT_PHONES": _list(env("ALERT_PHONES", "")),
    "ALERT_SMS_SEVERITIES": _list(env("ALERT_SMS_SEVERITIES", "critical")),
    "OFFLINE_MINUTES": 10, "CPU_ALERT": 85, "LOSS_ALERT": 20, "TIMEOUTS_ALERT": 3, "REJECTS_ALERT": 20,
    "REPORT_HOUR": 7,
    "REPORT_MODEL": "claude-opus-5-5",
}
# Optional: Claude writes the daily and weekly reports. Empty: a plain summary is sent instead.
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", "")

# Email (SMTP), for alerts and reports. Empty EMAIL_HOST: no email.
EMAIL_HOST = env("EMAIL_HOST", "")
EMAIL_PORT = int(env("EMAIL_PORT", "587"))
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_TIMEOUT = 20
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "") or EMAIL_HOST_USER or "webmaster@localhost"

# --- RADIUS ---
RADIUS_SECRET = env("RADIUS_SECRET", "")
RADIUS_COA_PORT = int(env("RADIUS_COA_PORT", "3799"))
RADIUS_INTERIM_INTERVAL = int(env("RADIUS_INTERIM_INTERVAL", "300"))

# --- M-Pesa Daraja ---
MPESA = {
    "ENV": env("MPESA_ENV", "sandbox"),  # sandbox | production
    "CONSUMER_KEY": env("MPESA_CONSUMER_KEY", ""),
    "CONSUMER_SECRET": env("MPESA_CONSUMER_SECRET", ""),
    "SHORTCODE": env("MPESA_SHORTCODE", ""),          # paybill, or store number for a till
    "PARTY_B": env("MPESA_PARTY_B", "") or env("MPESA_SHORTCODE", ""),  # till number for Buy Goods
    "PASSKEY": env("MPESA_PASSKEY", ""),
    "TRANSACTION_TYPE": env("MPESA_TRANSACTION_TYPE", "CustomerPayBillOnline"),  # or CustomerBuyGoodsOnline
    "CALLBACK_TOKEN": env("MPESA_CALLBACK_TOKEN", ""),
    "CALLBACK_BASE_URL": env("PUBLIC_BASE_URL", f"https://{DOMAIN}"),
    "ACCOUNT_REFERENCE": env("MPESA_ACCOUNT_REFERENCE", "WIFI"),
}

# Router hotspot login page, used when the customer reached the portal without the
# router's link_login (opened the site directly, or the parameters were lost).
HOTSPOT_LOGIN_URL = env("HOTSPOT_LOGIN_URL", "http://login.kredoh.com/login")
# Where customers land after logging in ("Start browsing" on the router page).
AFTER_LOGIN_URL = env("AFTER_LOGIN_URL", "https://www.google.com/")
# Customer care number shown on the portal, e.g. 0712 345 678. Empty hides the line.
# and email, shown in the portal footer. Set either to an empty value in .env to hide it.
SUPPORT_PHONE = env("SUPPORT_PHONE", "+254753242124").strip()
SUPPORT_EMAIL = env("SUPPORT_EMAIL", "info@bigmachini.net").strip()
# Welcome bonus: extra minutes on a phone number's first paid package. 0 turns it off.
NEW_CUSTOMER_BONUS_MINUTES = int(env("NEW_CUSTOMER_BONUS_MINUTES", "30"))
# Only packages up to this long get it (24 = up to 1 day; 7- and 30-day packages don't).
NEW_CUSTOMER_BONUS_MAX_PACKAGE_HOURS = int(env("NEW_CUSTOMER_BONUS_MAX_PACKAGE_HOURS", "24"))
# Only sell packages to phones that came through one of our hotspots: the router's login page
# must have sent a router name matching an active router in the admin. Signed-in staff can always
# buy (for testing). Off by default; run `manage.py check_router_names` before switching it on.
PORTAL_REQUIRE_HOTSPOT = env_bool("PORTAL_REQUIRE_HOTSPOT", False)
# With it on, how long after the hotspot sent a phone here it may still buy. After that the
# portal asks them to reconnect to the WiFi (stops buying from home in a browser used on the WiFi).
HOTSPOT_PARAMS_MAX_AGE = timedelta(minutes=int(env("HOTSPOT_PARAMS_MAX_AGE_MINUTES", "120")))

# --- Sponsored free WiFi (apps.ads) ---
# Key for hashing device MACs (HMAC-SHA256). Falls back to DJANGO_SECRET_KEY; set its own so
# rotating the Django key doesn't reset every device's daily cap and seen-ads history.
AD_DEVICE_HASH_KEY = env("AD_DEVICE_HASH_KEY", "") or SECRET_KEY
FREE_SESSIONS_PER_DEVICE_PER_DAY = int(env("FREE_SESSIONS_PER_DEVICE_PER_DAY", "2"))
AD_REPEAT_COOLDOWN_DAYS = int(env("AD_REPEAT_COOLDOWN_DAYS", "7"))   # 0 = never show a campaign twice
# Ad videos longer than this (plus 1 s grace) are refused in the admin and never shown.
# Customers watch the whole video (its own length) before getting the free minutes.
AD_MAX_VIDEO_SECONDS = int(env("AD_MAX_VIDEO_SECONDS", "30"))
# Uploads above this many MB are accepted with a warning (slow hotspot links).
AD_VIDEO_WARN_MB = float(env("AD_VIDEO_WARN_MB", "5"))
AD_VIEW_RETENTION_DAYS = int(env("AD_VIEW_RETENTION_DAYS", "60"))
# Completed views per site per hour above which new views are flagged and not billed.
AD_SITE_HOURLY_THRESHOLD = int(env("AD_SITE_HOURLY_THRESHOLD", "60"))
# Free logins only work from the MAC that watched the ad (RADIUS Calling-Station-Id check).
AD_BIND_LOGIN_TO_MAC = env_bool("AD_BIND_LOGIN_TO_MAC", True)
# Optional speed limit for free sessions, e.g. 1M/2M. Empty: none.
AD_FREE_RATE_LIMIT = env("AD_FREE_RATE_LIMIT", "")

# --- SMS receipts (optional) ---
SMS = {
    "PROVIDER": env("SMS_PROVIDER", ""),  # "" disables SMS; "bongasms" or "africastalking"
    # Africa's Talking only:
    "USERNAME": env("SMS_USERNAME", ""),
    "API_KEY": env("SMS_API_KEY", ""),
    "SENDER_ID": env("SMS_SENDER_ID", ""),
}
# The addresses must be https: they carry the API secret and customer PINs.
BONGA = {
    "CLIENT_ID": env("BONGA_CLIENT_ID", ""),
    "KEY": env("BONGA_KEY", ""),
    "SECRET": env("BONGA_SECRET", ""),
    "SERVICE_ID": env("BONGA_SERVICE_ID", "") or "1",
    # BongaSMS's documented address. It's plain http, so our key, secret and the customer's PIN
    # travel unencrypted. Their https one, https://app.bongasms.co.ke/api/send-sms-v1, returned
    # 500 for every message in December 2026: switch back with BONGA_SEND_URL once it works.
    "SEND_URL": env("BONGA_SEND_URL", "") or "http://167.172.14.50:4002/v1/send-sms",
    "DELIVERY_URL": env("BONGA_DELIVERY_URL", "") or "https://app.bongasms.co.ke/api/fetch-delivery",
}


# --- Admin theme (django-unfold) ---
from django.templatetags.static import static  # noqa: E402
from django.urls import reverse_lazy  # noqa: E402


def _nav(title, icon, url_name):
    item = {"title": title, "icon": icon, "link": reverse_lazy(url_name)}
    # "admin:payments_payment_changelist": shown only to staff who may view payments.
    if url_name.startswith("admin:") and url_name.endswith("_changelist"):
        app_model = url_name.removeprefix("admin:").removesuffix("_changelist")
        app, _, model = app_model.partition("_")
        item["permission"] = lambda request: request.user.has_perm(f"{app}.view_{model}")
    return item


UNFOLD = {
    "SITE_TITLE": "Kredoh WiFi",
    "SITE_HEADER": "Kredoh WiFi",
    # Unfold swaps these with its light/dark theme: white logo on the dark admin.
    "SITE_LOGO": {"light": lambda request: static("portal/logo.png"),
                  "dark": lambda request: static("portal/logo-white.png")},
    "SITE_FAVICONS": [{"rel": "icon", "sizes": "32x32", "type": "image/png",
                       "href": lambda request: static("portal/favicon-32.png")}],
    # Kredoh purple, with 600 = #7D4CF5 (Unfold's buttons and active links use 600).
    "COLORS": {"primary": {
        "50": "#F5F1FF", "100": "#ECE4FF", "200": "#DACCFE", "300": "#C1A8FC", "400": "#A381FA",
        "500": "#9466FA", "600": "#7D4CF5", "700": "#6534E0", "800": "#5228B8", "900": "#432393",
        "950": "#2A1466",
    }},
    "SITE_URL": "/",
    "SHOW_VIEW_ON_SITE": False,
    "DASHBOARD_CALLBACK": "apps.reports.dashboard.dashboard_callback",
    "SIDEBAR": {
        "show_search": True,
        "show_all_applications": True,
        "navigation": [
            {"title": "Dashboard", "items": [_nav("Dashboard", "dashboard", "admin:index")]},
            {"title": "Sales", "separator": True, "items": [
                _nav("Payments", "payments", "admin:payments_payment_changelist"),
                _nav("M-Pesa callbacks", "receipt_long", "admin:payments_mpesacallback_changelist"),
                _nav("SMS messages", "sms", "admin:payments_smsmessage_changelist"),
                _nav("Plans", "sell", "admin:plans_plan_changelist"),
            ]},
            {"title": "Customers", "separator": True, "items": [
                _nav("Customers", "group", "admin:customers_customer_changelist"),
                _nav("Subscriptions", "card_membership", "admin:customers_subscription_changelist"),
                _nav("Online now", "wifi", "admin:reports_onlineuser_changelist"),
            ]},
            {"title": "Network", "separator": True, "items": [
                _nav("Routers", "router", "admin:routers_router_changelist"),
                _nav("Accounting sessions", "history", "admin:radius_radacct_changelist"),
                _nav("Login attempts", "login", "admin:radius_radpostauth_changelist"),
                _nav("User checks", "key", "admin:radius_radcheck_changelist"),
                _nav("User replies", "reply", "admin:radius_radreply_changelist"),
                _nav("User groups", "group_work", "admin:radius_radusergroup_changelist"),
                _nav("Group replies", "tune", "admin:radius_radgroupreply_changelist"),
            ]},
            {"title": "Reports", "separator": True, "items": [
                _nav("Sales report", "bar_chart", "admin:reports_salesreport_changelist"),
            ]},
            {"title": "Monitoring", "separator": True, "items": [
                _nav("Alerts", "notifications", "admin:monitoring_alert_changelist"),
                _nav("Router checks", "monitor_heart", "admin:monitoring_routercheck_changelist"),
                _nav("Outages and time given back", "update", "admin:monitoring_outage_changelist"),
                _nav("Daily and weekly reports", "summarize", "admin:monitoring_report_changelist"),
            ]},
            {"title": "Sponsored WiFi", "separator": True, "items": [
                _nav("Campaigns", "campaign", "admin:ads_campaign_changelist"),
                _nav("Sponsors", "handshake", "admin:ads_sponsor_changelist"),
                _nav("Ad views", "smart_display", "admin:ads_adview_changelist"),
                _nav("Free logins", "wifi_tethering", "admin:ads_freeaccess_changelist"),
            ]},
            {"title": "Staff", "separator": True, "collapsible": True, "items": [
                _nav("Users", "person", "admin:auth_user_changelist"),
                _nav("Groups", "admin_panel_settings", "admin:auth_group_changelist"),
            ]},
        ],
    },
}

from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest import mock

import anthropic
import requests
from django.contrib.auth.models import Group, User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.payments.models import Payment
from apps.plans.models import Plan
from apps.radius.models import RadAcct
from apps.routers.access import MANAGER_GROUP
from apps.routers.models import Router

from . import checks, reports
from .models import Alert, Report, RouterCheck
from .router_api import parse_uptime, read_router

MONITOR = {"ROUTER_USER": "monitor", "ROUTER_PASSWORD": "pw-test", "ROUTER_PORT": 80, "WINBOX_PORT": 8291,
           "PING_HOST": "8.8.8.8", "ALERT_EMAILS": ["ops@example.test"], "ALERT_PHONES": ["0711000000"],
           "ALERT_SMS_SEVERITIES": ["critical"], "OFFLINE_MINUTES": 10, "CPU_ALERT": 85, "LOSS_ALERT": 20,
           "TIMEOUTS_ALERT": 3, "REJECTS_ALERT": 20, "REPORT_HOUR": 7, "OUTAGE_MAX_KB_PER_MIN": 50, "REPORT_MODEL": "claude-opus-5-5"}
SETTINGS = dict(MONITOR=MONITOR, EMAIL_HOST="smtp.example.test", DEFAULT_FROM_EMAIL="wifi@example.test",
                EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", ANTHROPIC_API_KEY="")


def rest_router(uptime="2d3h", cpu="10", ether2="true", loss="0", timeouts="0", rejects="0", active=2):
    """A fake router REST interface for requests.Session."""
    def get(url, **kw):
        path = url.split("/rest/")[1]
        body = {"system/resource": {"uptime": uptime, "cpu-load": cpu, "free-memory": "20000000",
                                    "total-memory": "67108864", "version": "7.24.7 (long-term)"},
                "interface": [{"name": "ether1", "type": "ether", "running": "true"},
                              {"name": "ether2", "type": "ether", "running": ether2},
                              {"name": "wg-cloud", "type": "wg", "running": "true"}],
                "ip/hotspot/active": [{"user": "x"}] * active,
                "ip/hotspot/host": [{"authorized": "true"}, {"authorized": "false"}]}[path]
        return mock.Mock(status_code=200, json=mock.Mock(return_value=body), raise_for_status=mock.Mock())

    def post(url, json=None, **kw):
        path = url.split("/rest/")[1]
        body = {"ping": [{"seq": "0", "sent": "1", "received": "1"},
                         {"seq": "4", "sent": "5", "received": "5", "packet-loss": loss}],
                "radius/monitor": [{"requests": "50", "accepts": "40", "rejects": rejects, "timeouts": timeouts}]}[path]
        return mock.Mock(status_code=200, json=mock.Mock(return_value=body), raise_for_status=mock.Mock())
    return mock.patch.multiple(requests.Session, get=mock.Mock(side_effect=get), post=mock.Mock(side_effect=post))


def unreachable():
    return mock.patch.multiple(requests.Session, get=mock.Mock(side_effect=requests.ConnectTimeout()),
                               post=mock.Mock(side_effect=requests.ConnectTimeout()))


@override_settings(**SETTINGS)
class RouterApiTests(TestCase):
    def setUp(self):
        self.router = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")

    def test_parse_uptime(self):
        self.assertEqual(parse_uptime("1w2d3h4m5s"), 604800 + 2 * 86400 + 3 * 3600 + 4 * 60 + 5)
        self.assertEqual(parse_uptime("45s"), 45)
        self.assertIsNone(parse_uptime(""))

    def test_reads_everything_over_rest(self):
        with rest_router(loss="40", timeouts="7", rejects="3"):
            r = read_router(self.router)
        self.assertTrue(r.reachable)
        self.assertEqual(r.error, "")
        self.assertEqual(r.values, {"uptime_seconds": 183600, "cpu_load": 10, "free_memory": 20000000,
                                    "total_memory": 67108864, "version": "7.24.7 (long-term)",
                                    "ports": {"ether1": True, "ether2": True}, "active_users": 2,
                                    "unpaid_devices": 1, "internet_loss": 40, "radius_timeouts": 7,
                                    "radius_rejects": 3})

    def test_rest_down_falls_back_to_winbox_port(self):
        with unreachable(), mock.patch("apps.monitoring.router_api._port_open", return_value=True) as probe:
            r = read_router(self.router)
        probe.assert_called_once_with("10.8.0.4", 8291)
        self.assertTrue(r.reachable)
        self.assertIn("REST failed", r.error)
        with unreachable(), mock.patch("apps.monitoring.router_api._port_open", return_value=False):
            self.assertFalse(read_router(self.router).reachable)

    def test_without_login_only_probes(self):
        with override_settings(MONITOR={**MONITOR, "ROUTER_USER": ""}), \
                mock.patch("apps.monitoring.router_api._port_open", return_value=True), \
                mock.patch.object(requests.Session, "get") as get:
            self.assertTrue(read_router(self.router).reachable)
        get.assert_not_called()


@override_settings(**SETTINGS)
@mock.patch("apps.monitoring.notify.send_sms", return_value=SimpleNamespace(ok=True))
class AlertRuleTests(TestCase):
    def setUp(self):
        self.router = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        self.t = timezone.now() - timedelta(hours=1)

    def run_check(self, ctx):
        self.t += timedelta(minutes=5)
        with ctx, mock.patch("django.utils.timezone.now", return_value=self.t), \
                mock.patch("apps.monitoring.router_api._port_open", return_value=False):
            RadAcct.objects.update_or_create(acctuniqueid="live", defaults=dict(
                acctsessionid="a", username="u", nasipaddress="10.8.0.4", acctstarttime=self.t,
                acctupdatetime=self.t))
            return checks.check_router(self.router)

    def alerts(self, kind):
        return Alert.objects.filter(router=self.router, kind=kind)

    def test_offline_after_10_minutes_then_recovery(self, sms):
        self.run_check(rest_router())
        for _ in range(2):
            self.run_check(unreachable())
        self.assertFalse(self.alerts("offline").exists())  # 5 minutes down: not yet
        self.run_check(unreachable())
        alert = self.alerts("offline").get()
        self.assertTrue(alert.is_open and alert.notified)
        self.assertEqual(alert.severity, "critical")
        self.assertIn("for 10 min", alert.message)
        sms.assert_called_once()  # critical goes by SMS too
        self.assertEqual(sms.call_args.args[0], "254711000000")
        self.run_check(unreachable())
        self.assertEqual(self.alerts("offline").count(), 1)  # no repeat
        self.assertEqual(len(mail.outbox), 1)
        self.run_check(rest_router())
        alert.refresh_from_db()
        self.assertFalse(alert.is_open)
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("back online", mail.outbox[1].subject)
        self.assertEqual(mail.outbox[1].to, ["ops@example.test"])

    def test_restart(self, sms):
        self.run_check(rest_router(uptime="3d"))
        self.run_check(rest_router(uptime="4m"))
        alert = self.alerts("restarted").get()
        self.assertFalse(alert.is_open)
        self.assertIn("restarted about 4 min ago", alert.message)
        self.assertEqual(len(mail.outbox), 1)
        sms.assert_not_called()  # info: email only

    def test_eap_port_needs_two_checks_down(self, sms):
        self.run_check(rest_router())
        self.run_check(rest_router(ether2="false"))
        self.assertFalse(self.alerts("port_down").exists())
        self.run_check(rest_router(ether2="false"))
        self.assertEqual(self.alerts("port_down").get().subject, "ether2")
        self.run_check(rest_router())
        self.assertFalse(self.alerts("port_down").get().is_open)

    def test_cpu_over_85_for_three_checks(self, sms):
        for _ in range(2):
            self.run_check(rest_router(cpu="95"))
        self.assertFalse(self.alerts("cpu_high").exists())
        self.run_check(rest_router(cpu="92"))
        self.assertTrue(self.alerts("cpu_high").get().is_open)
        self.run_check(rest_router(cpu="30"))
        self.assertFalse(self.alerts("cpu_high").get().is_open)

    def test_packet_loss_twice(self, sms):
        self.run_check(rest_router(loss="60"))
        self.assertFalse(self.alerts("internet_loss").exists())
        self.run_check(rest_router(loss="40"))
        self.assertIn("losing 40%", self.alerts("internet_loss").get().message)

    def test_radius_counters(self, sms):
        self.run_check(rest_router(timeouts="10", rejects="100"))
        self.run_check(rest_router(timeouts="15", rejects="125"))
        self.assertTrue(self.alerts("radius_timeouts").get().is_open)
        self.assertIn("25 logins were refused", self.alerts("login_failures").get().message)
        self.run_check(rest_router(timeouts="15", rejects="126"))
        self.assertFalse(Alert.objects.filter(resolved_at=None).exists())
        self.run_check(rest_router(timeouts="0", rejects="0"))  # counters reset by a restart: no alert
        self.assertEqual(Alert.objects.filter(kind__in=["radius_timeouts", "login_failures"]).count(), 2)

    def test_no_usage_reports_for_15_minutes(self, sms):
        check = self.run_check(rest_router())
        RadAcct.objects.update(acctstarttime=self.t - timedelta(hours=1), acctupdatetime=self.t - timedelta(minutes=20))
        checks.Rules(self.router, check).accounting()
        self.assertTrue(self.alerts("radius_stale").get().is_open)

    def test_nothing_sent_without_recipients(self, sms):
        with override_settings(MONITOR={**MONITOR, "ALERT_EMAILS": [], "ALERT_PHONES": []}):
            self.run_check(rest_router(uptime="3d"))
            self.run_check(rest_router(uptime="1m"))
        self.assertFalse(self.alerts("restarted").get().notified)
        self.assertEqual(mail.outbox, [])


def claude_reply(text="All fine.", stop_reason="end_turn"):
    return SimpleNamespace(stop_reason=stop_reason, model="claude-opus-5-5",
                           content=[SimpleNamespace(type="thinking", thinking=""),
                                    SimpleNamespace(type="text", text=text)])


@override_settings(**SETTINGS)
class ReportTests(TestCase):
    MONDAY_8AM = datetime(2030, 12, 16, 5, 0, tzinfo=dt_timezone.utc)

    def setUp(self):
        self.router = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        with mock.patch("apps.plans.signals.sync_plan_group"):
            plan = Plan.objects.create(name="1 Hour", slug="rp1", price_kes=10, duration_minutes=60)
        sale_time = self.MONDAY_8AM - timedelta(hours=10)
        p = Payment.objects.create(phone="254711222333", plan=plan, amount=10, router=self.router,
                                   status=Payment.Status.SUCCESS, mpesa_receipt="SECRETRCPT")
        Payment.objects.filter(pk=p.pk).update(created_at=sale_time)
        RadAcct.objects.create(acctsessionid="s", acctuniqueid="u", username="254711222333",
                               nasipaddress="10.8.0.4", acctstarttime=sale_time, acctoutputoctets=2 * 1024 ** 3,
                               acctinputoctets=1024 ** 3, callingstationid="AA:BB:CC:DD:EE:FF")

    def make(self, period="daily"):
        with mock.patch("django.utils.timezone.now", return_value=self.MONDAY_8AM):
            return reports.make_report(period)

    def test_plain_report_without_api_key(self):
        report = self.make()
        self.assertEqual((report.written_by, report.error), ("", ""))
        self.assertEqual(timezone.localtime(report.ends_at).hour, 7)
        self.assertIn("Sales: KES 10 from 1 payments", report.text)
        self.assertIn("Data 2.0 GB down, 1.0 GB up", report.text)
        self.assertIn("Busiest: 22:00 (1 logins)", report.text)
        self.assertTrue(report.emailed)
        self.assertIsNone(self.make())  # once per period

    @override_settings(ANTHROPIC_API_KEY="test-key")
    def test_claude_writes_it_with_totals_only(self):
        with mock.patch("anthropic.resources.beta.messages.Messages.create", return_value=claude_reply()) as create:
            report = self.make("weekly")
        self.assertEqual((report.text, report.written_by), ("All fine.", "claude-opus-5-5"))
        kw = create.call_args.kwargs
        self.assertEqual(kw["model"], "claude-opus-5-5")
        self.assertEqual(kw["output_config"], {"effort": "medium"})
        self.assertEqual((kw["betas"], kw["fallbacks"]), (["server-side-fallback-2026-07-01"], "default"))
        self.assertNotIn("temperature", kw)
        self.assertNotIn("thinking", kw)
        sent = kw["messages"][0]["content"]
        self.assertIn("previous_period", sent)
        for private in ("254711222333", "711222333", "SECRETRCPT", "AA:BB:CC"):
            self.assertNotIn(private, sent)

    @override_settings(ANTHROPIC_API_KEY="test-key")
    def test_falls_back_to_plain_text(self):
        for result, error in ((claude_reply(stop_reason="refusal"), "declined"),
                              (anthropic.APIConnectionError(request=mock.Mock()), "unreachable")):
            Report.objects.all().delete()
            with self.subTest(error), mock.patch("anthropic.resources.beta.messages.Messages.create",
                                                 side_effect=[result]):
                report = self.make()
            self.assertIn(error, report.error)
            self.assertIn("Sales: KES 10", report.text)
            self.assertEqual(report.written_by, "")


class MonitoringAdminTests(TestCase):
    def test_site_manager_sees_own_router_alerts_but_not_reports(self):
        mine = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        theirs = Router.objects.create(name="router-1", wg_peer_name="r1", tunnel_ip="10.8.0.2")
        for r in (mine, theirs):
            Alert.objects.create(router=r, kind="offline", message=f"{r.name} is down")
            RouterCheck.objects.create(router=r, reachable=True, cpu_load=12)
        Report.objects.create(period="daily", starts_at=timezone.now(), ends_at=timezone.now(), text="x")
        user = User.objects.create_user("site", password="pw-for-tests-only", is_staff=True)
        user.groups.add(Group.objects.get(name=MANAGER_GROUP))
        mine.managers.add(user)
        self.client.force_login(user)
        alerts = self.client.get(reverse("admin:monitoring_alert_changelist")).content.decode()
        self.assertIn("kata-kiu", alerts)
        self.assertNotIn("router-1", alerts)
        page = self.client.get(reverse("admin:monitoring_routercheck_changelist")).content.decode()
        self.assertNotIn("router-1", page)
        self.assertEqual(self.client.get(reverse("admin:monitoring_report_changelist")).status_code, 403)

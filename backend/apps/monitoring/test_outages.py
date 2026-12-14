from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.customers.models import Customer, Subscription
from apps.plans.models import Plan
from apps.portal.customer import package_status
from apps.radius.models import RadAcct, RadCheck
from apps.radius.services import expiration_value
from apps.routers.access import MANAGER_GROUP
from apps.routers.models import Router

from . import checks, outages
from .models import Outage, RouterCheck, TimeCredit
from .tests import SETTINGS

MIN = timedelta(minutes=1)


@override_settings(**SETTINGS)
@mock.patch("apps.monitoring.notify.send_sms")
class OutageCreditTests(TestCase):
    def setUp(self):
        self.router = Router.objects.create(name="kata-kiu", wg_peer_name="kata", tunnel_ip="10.8.0.4")
        self.other = Router.objects.create(name="router-1", wg_peer_name="r1", tunnel_ip="10.8.0.2")
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="3 Hours", slug="h3", price_kes=20, duration_minutes=180)
        self.now = timezone.now()
        # Outage: last good check 60 min ago, first good one again 20 min ago (40 min down).
        self.start, self.end = self.now - 60 * MIN, self.now - 20 * MIN

    def check(self, router, at, reachable, uptime=None):
        c = RouterCheck.objects.create(router=router, reachable=reachable, uptime_seconds=uptime)
        RouterCheck.objects.filter(pk=c.pk).update(checked_at=at)
        c.refresh_from_db()
        return c

    def outage(self, router=None, start=None, end=None, step=5, uptime=None):
        """Checks every `step` min: good at start, failing in between, good again at end. Runs the rules."""
        router, start, end = router or self.router, start or self.start, end or self.end
        self.check(router, start, True, uptime=999999)
        t = start + step * MIN
        while t < end:
            c = self.check(router, t, False)
            if t == start + step * MIN:  # the first failed check notes the open sessions
                with mock.patch("django.utils.timezone.now", return_value=t):
                    checks.Rules(router, c).run()
            t += step * MIN
        last = self.check(router, end, True, uptime=uptime)
        with mock.patch("django.utils.timezone.now", return_value=end):
            checks.Rules(router, last).run()

    def sub(self, phone, starts, expires, router=None, status=Subscription.Status.ACTIVE):
        customer, _ = Customer.objects.get_or_create(phone=phone)
        return Subscription.objects.create(customer=customer, plan=self.plan, router=router or self.router,
                                           starts_at=starts, expires_at=expires, status=status)

    def settle(self):
        outages.settle_outages()
        return Outage.objects.get(router=self.router) if Outage.objects.filter(router=self.router).exists() else None

    def test_running_package_gets_the_outage_back(self, sms):
        a = self.sub("254700000001", self.start - 60 * MIN, self.now + 60 * MIN)
        before = a.expires_at
        self.outage()
        outage = self.settle()
        self.assertEqual((outage.status, outage.started_at, outage.ended_at),
                         (Outage.Status.CREDITED, self.start, self.end))
        a.refresh_from_db()
        self.assertEqual(a.expires_at, before + 40 * MIN)
        self.assertEqual(RadCheck.objects.get(username="254700000001", attribute="Expiration").value,
                         expiration_value(a.expires_at))
        credit = TimeCredit.objects.get()
        self.assertEqual(credit.minutes, 40)
        self.assertIn("1 customers given time back", mail.outbox[-1].subject)
        self.assertIn("given back 40–40 min", mail.outbox[-1].body)
        outages.settle_outages()
        outages.give_time_back(outage)
        a.refresh_from_db()
        self.assertEqual(a.expires_at, before + 40 * MIN)  # never twice
        sms.assert_not_called()

    def test_package_that_ended_during_the_outage_is_reopened(self, sms):
        b = self.sub("254700000002", self.start - 165 * MIN, self.start + 15 * MIN, status=Subscription.Status.EXPIRED)
        self.outage()
        self.settle()
        b.refresh_from_db()
        self.assertEqual(b.status, Subscription.Status.ACTIVE)
        self.assertEqual(TimeCredit.objects.get().minutes, 15)
        self.assertAlmostEqual((b.expires_at - timezone.now()).total_seconds(), 15 * 60, delta=5)

    def test_credit_capped_at_package_length(self, sms):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            short = Plan.objects.create(name="30 min", slug="m30", price_kes=5, duration_minutes=30)
        c = self.sub("254700000003", self.start - 5 * MIN, self.start + 25 * MIN)
        c.plan = short
        c.save()
        self.outage()
        self.settle()
        self.assertEqual(TimeCredit.objects.get().minutes, 25)

    def test_who_is_not_credited(self, sms):
        self.sub("254700000004", self.start - 10 * MIN, self.now + 60 * MIN, router=self.other)  # other site
        self.sub("254700000005", self.start + 5 * MIN, self.now + 60 * MIN)  # bought during the outage
        self.sub("254700000006", self.start - 200 * MIN, self.start - 5 * MIN,
                 status=Subscription.Status.EXPIRED)  # ended before it
        browsing = self.sub("254700000007", self.start - 10 * MIN, self.now + 60 * MIN)
        session = self.session(browsing, 5_000_000)
        self.outage()  # only the VPN dropped: they kept browsing
        RadAcct.objects.filter(pk=session.pk).update(acctinputoctets=40_000_000, acctoutputoctets=60_000_000,
                                                     acctupdatetime=self.end + 3 * MIN)
        outage = self.settle()
        self.assertEqual(outage.status, Outage.Status.CREDITED)
        self.assertFalse(TimeCredit.objects.exists())
        self.assertIn("no time was added", mail.outbox[-1].body)

    def session(self, sub, octets, minutes_before=2):
        return RadAcct.objects.create(acctsessionid="s", acctuniqueid=f"u{sub.pk}", username=sub.radius_username,
                                      nasipaddress="10.8.0.4", acctstarttime=self.start - 30 * MIN,
                                      acctupdatetime=self.start - minutes_before * MIN,
                                      acctinputoctets=octets // 2, acctoutputoctets=octets // 2)

    def test_logged_in_without_internet_is_credited(self, sms):
        idle = self.sub("254700000008", self.start - 10 * MIN, self.now + 60 * MIN)
        session = self.session(idle, 5_000_000)
        self.outage()  # internet line down, router on: the session stays open
        # 45 min between the two reports, 300 KB moved: under 50 KB/min.
        RadAcct.objects.filter(pk=session.pk).update(acctinputoctets=2_650_000, acctoutputoctets=2_650_000,
                                                     acctupdatetime=self.end + 3 * MIN)
        self.settle()
        self.assertEqual(TimeCredit.objects.get().subscription, idle)

    def test_session_without_a_report_before_is_credited(self, sms):
        late = self.sub("254700000009", self.start - 10 * MIN, self.now + 60 * MIN)
        self.outage()
        self.session(late, 0)  # not in the snapshot: nothing to compare with
        RadAcct.objects.filter(username=late.radius_username).update(
            acctinputoctets=90_000_000, acctupdatetime=self.end + 3 * MIN)
        self.settle()
        self.assertEqual(TimeCredit.objects.count(), 1)

    def test_short_drop_ignored_but_close_drops_merge(self, sms):
        self.sub("254700000001", self.start - 10 * MIN, self.now + 60 * MIN)
        self.outage(start=self.now - 70 * MIN, end=self.now - 62 * MIN, step=4)  # 8 min
        self.check(self.router, self.now - 57 * MIN, True)
        self.check(self.router, self.now - 52 * MIN, False)  # down again 5 min later
        with mock.patch("django.utils.timezone.now", return_value=self.now - 51 * MIN):
            outages.settle_outages()  # waits: the two may merge
        self.assertTrue(Outage.objects.exists())
        last = self.check(self.router, self.now - 48 * MIN, True)  # 9 min down
        with mock.patch("django.utils.timezone.now", return_value=self.now - 48 * MIN):
            checks.Rules(self.router, last).run()
        outage = self.settle()
        self.assertEqual(outage.started_at, self.now - 70 * MIN)
        self.assertEqual(TimeCredit.objects.get().minutes, 22)

        Outage.objects.all().delete()
        TimeCredit.objects.all().delete()
        self.outage(start=self.now - 40 * MIN, end=self.now - 32 * MIN, step=4)
        self.assertIsNone(self.settle())  # a lone 8-minute drop

    def test_gap_without_checks_is_not_an_outage(self, sms):
        self.check(self.router, self.start, True)
        last = self.check(self.router, self.end, True)
        checks.Rules(self.router, last).run()
        self.check(self.router, self.end + 5 * MIN, False)
        last = self.check(self.router, self.end + 50 * MIN, True)  # worker was off for 45 min
        checks.Rules(self.router, last).run()
        self.assertFalse(Outage.objects.exists())

    def test_all_routers_down_is_held_then_given_by_hand_and_undone(self, sms):
        a = self.sub("254700000001", self.start - 10 * MIN, self.now + 60 * MIN)
        before = a.expires_at
        self.check(self.other, self.start - 2 * MIN, True)
        self.check(self.other, self.start + 10 * MIN, False)
        self.outage()
        outage = self.settle()
        self.assertEqual(outage.status, Outage.Status.HELD)
        self.assertFalse(TimeCredit.objects.exists())
        self.assertIn("NOT given back", mail.outbox[-1].subject)

        boss = User.objects.create_superuser("boss", "boss@example.test", "pw-for-tests-only")
        self.client.force_login(boss)
        url = reverse("admin:monitoring_outage_changelist")
        self.client.post(url, {"action": "give_time_back", "_selected_action": [outage.pk]})
        a.refresh_from_db()
        self.assertEqual(a.expires_at, before + 40 * MIN)
        self.client.post(url, {"action": "undo_time_back", "_selected_action": [outage.pk]})
        a.refresh_from_db()
        self.assertEqual(a.expires_at, before)
        self.assertEqual(Outage.objects.get().status, Outage.Status.UNDONE)
        self.assertEqual(RadCheck.objects.get(username="254700000001", attribute="Expiration").value,
                         expiration_value(before))

    def test_customer_sees_the_line_once(self, sms):
        a = self.sub("254700000001", self.start - 10 * MIN, self.now + 60 * MIN)
        self.outage(uptime=600)  # restarted 10 min before the first good check: power cut
        self.settle()
        first = package_status(a.customer)["credit"]
        self.assertIn("We added 40 min to your package because of a power cut at kata-kiu", first)
        self.assertIn(f"{timezone.localtime(self.start):%H:%M}–{timezone.localtime(self.end):%H:%M}", first)
        self.assertIsNone(package_status(a.customer)["credit"])

    def test_wording_without_restart(self, sms):
        a = self.sub("254700000001", self.start - 10 * MIN, self.now + 60 * MIN)
        self.outage()
        self.settle()
        self.assertIn("because the WiFi at kata-kiu was offline", package_status(a.customer)["credit"])

    def test_site_manager_sees_own_outages_without_actions(self, sms):
        self.outage()
        self.outage(router=self.other)
        user = User.objects.create_user("site", password="pw-for-tests-only", is_staff=True)
        user.groups.add(Group.objects.get(name=MANAGER_GROUP))
        self.router.managers.add(user)
        self.client.force_login(user)
        html = self.client.get(reverse("admin:monitoring_outage_changelist")).content.decode()
        self.assertIn("kata-kiu", html)
        self.assertNotIn("router-1", html)
        self.assertNotIn("give_time_back", html)

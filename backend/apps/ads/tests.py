from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.radius.models import RadCheck, RadReply
from apps.routers.models import Router

from . import services
from .models import AdView, Campaign, FreeAccess, PollOption, PollTally, Sponsor
from .report import poll_report

MAC = "aa:bb:cc:dd:ee:01"
MAC2 = "AA-BB-CC-DD-EE-02"


class AdsTestCase(TestCase):
    def setUp(self):
        self.router = Router.objects.create(name="shop1", wg_peer_name="shop1", tunnel_ip="10.8.0.2")
        self.other_router = Router.objects.create(name="shop2", wg_peer_name="shop2", tunnel_ip="10.8.0.3")
        self.sponsor = Sponsor.objects.create(name="Acme Water", kind=Sponsor.Kind.BRAND)
        self.dhash = services.device_hash(MAC)

    def campaign(self, title="Drink water", budget="100", price="1", **kw):
        c = Campaign.objects.create(sponsor=self.sponsor, title=title, video_url="https://wifi.example/a.mp4",
                                    poll_question="Do you drink water?", budget_kes=Decimal(budget),
                                    price_per_view_kes=Decimal(price),
                                    starts_at=timezone.now() - timedelta(days=30), **kw)
        PollOption.objects.create(campaign=c, text="Yes", order=1)
        PollOption.objects.create(campaign=c, text="No", order=2)
        return c

    def completed_view(self, campaign, dhash=None, ago=timedelta(0), router=None, flagged=False):
        when = timezone.now() - ago
        return AdView.objects.create(campaign=campaign, device_hash=dhash or self.dhash, router=router or self.router,
                                     started_at=when - timedelta(seconds=40), completed_at=when,
                                     status=AdView.Status.COMPLETED, flagged=flagged)

    def started_view(self, campaign, mac=MAC, seconds_ago=40):
        return AdView.objects.create(campaign=campaign, device_hash=services.device_hash(mac), router=self.router,
                                     started_at=timezone.now() - timedelta(seconds=seconds_ago))


class DeviceHashTests(AdsTestCase):
    def test_hash_ignores_mac_format_and_is_not_the_mac(self):
        self.assertEqual(services.device_hash("AA:BB:CC:DD:EE:01"), services.device_hash("aa-bb-cc-dd-ee-01"))
        self.assertEqual(len(self.dhash), 64)
        self.assertNotIn("aabbccddee01", self.dhash.lower())
        self.assertIsNone(services.device_hash("not-a-mac"))
        self.assertIsNone(services.device_hash(""))

    @override_settings(AD_DEVICE_HASH_KEY="another-key")
    def test_hash_depends_on_secret_key(self):
        self.assertNotEqual(services.device_hash(MAC), self.dhash)


@override_settings(AD_REPEAT_COOLDOWN_DAYS=7, FREE_SESSIONS_PER_DEVICE_PER_DAY=10)
class SelectionTests(AdsTestCase):
    def test_picks_campaign_with_most_budget_left(self):
        self.campaign("Small", budget="10")
        big = self.campaign("Big", budget="50")
        self.assertEqual(services.pick_campaign(self.router, self.dhash), big)

    def test_skips_campaign_seen_within_cooldown(self):
        seen = self.campaign("Seen", budget="50")
        other = self.campaign("Other", budget="10")
        self.completed_view(seen, ago=timedelta(days=3))
        self.assertEqual(services.pick_campaign(self.router, self.dhash), other)
        # A different device still gets the bigger one.
        self.assertEqual(services.pick_campaign(self.router, services.device_hash(MAC2)), seen)

    def test_seen_campaign_comes_back_after_cooldown(self):
        seen = self.campaign("Seen", budget="50")
        self.completed_view(seen, ago=timedelta(days=8))
        self.assertEqual(services.pick_campaign(self.router, self.dhash), seen)

    @override_settings(AD_REPEAT_COOLDOWN_DAYS=0)
    def test_cooldown_zero_never_repeats(self):
        seen = self.campaign("Seen", budget="50")
        self.completed_view(seen, ago=timedelta(days=300))
        self.assertIsNone(services.pick_campaign(self.router, self.dhash))

    def test_no_eligible_campaign_offers_nothing(self):
        only = self.campaign()
        self.completed_view(only, ago=timedelta(days=1))
        self.assertIsNone(services.pick_campaign(self.router, self.dhash))
        html = self.client.get("/", {"mac": MAC, "router": "shop1"}).content.decode()
        self.assertNotIn("free-btn", html)
        self.assertIn("Pay with M-Pesa", html)

    def test_targeting_dates_and_inactive(self):
        elsewhere = self.campaign("Elsewhere", budget="90")
        elsewhere.routers.add(self.other_router)
        self.campaign("Ended", budget="80", ends_at=timezone.now() - timedelta(hours=1))
        self.campaign("Off", budget="70", is_active=False)
        here = self.campaign("Here", budget="5")
        here.routers.add(self.router)
        self.assertEqual(services.pick_campaign(self.router, self.dhash), here)
        self.assertEqual(services.pick_campaign(self.other_router, self.dhash), elsewhere)
        self.assertIsNone(services.pick_campaign(None, self.dhash))  # unknown site: untargeted only

    def test_exclusive_campaign_wins_at_its_site(self):
        self.campaign("Big", budget="90")
        excl = self.campaign("Exclusive", budget="5", exclusive=True)
        excl.routers.add(self.router)
        self.assertEqual(services.pick_campaign(self.router, self.dhash), excl)

    def test_targeting_does_not_inflate_spend(self):
        c = self.campaign(budget="3")
        c.routers.add(self.router, self.other_router)
        self.completed_view(c, dhash="x" * 64)
        self.assertEqual(Campaign.objects.with_stats().get(pk=c.pk).remaining, Decimal("2"))


@override_settings(FREE_SESSIONS_PER_DEVICE_PER_DAY=2, AD_MIN_WATCH_SECONDS=30, AD_REPEAT_COOLDOWN_DAYS=7)
@mock.patch("apps.ads.services.coa.disconnect_everywhere")
class FinishTests(AdsTestCase):
    def test_daily_cap(self, _coa):
        a, b, c = self.campaign("A"), self.campaign("B"), self.campaign("C")
        self.completed_view(a)
        self.assertIsNotNone(services.pick_campaign(self.router, self.dhash))
        self.completed_view(b)
        self.assertTrue(services.daily_cap_reached(self.dhash))
        self.assertIsNone(services.pick_campaign(self.router, self.dhash))
        view = self.started_view(c)  # started before the cap was hit
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, c.options.first(), MAC)
        self.assertEqual(ctx.exception.code, "cap")
        view.refresh_from_db()
        self.assertEqual(view.status, AdView.Status.REJECTED)
        self.assertFalse(PollTally.objects.exists())

    def test_yesterdays_views_do_not_count_toward_cap(self, _coa):
        a, b = self.campaign("A"), self.campaign("B")
        self.completed_view(a, ago=timedelta(days=1, hours=1))
        self.completed_view(b, ago=timedelta(days=2))
        self.assertFalse(services.daily_cap_reached(self.dhash))

    def test_too_fast_completion_rejected(self, _coa):
        c = self.campaign()
        view = self.started_view(c, seconds_ago=5)
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, c.options.first(), MAC)
        self.assertEqual(ctx.exception.code, "too_fast")
        view.refresh_from_db()
        self.assertEqual(view.status, AdView.Status.STARTED)  # can still finish after waiting
        self.assertFalse(FreeAccess.objects.exists())
        self.assertFalse(PollTally.objects.exists())

    def test_other_device_cannot_finish_view(self, _coa):
        c = self.campaign()
        view = self.started_view(c, mac=MAC)
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, c.options.first(), MAC2)
        self.assertEqual(ctx.exception.code, "device")

    def test_view_cannot_be_finished_twice(self, _coa):
        c = self.campaign()
        view = self.started_view(c)
        services.finish_view(view, c.options.first(), MAC)
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, c.options.first(), MAC)
        self.assertEqual(ctx.exception.code, "used")

    def test_poll_tally_increments_without_device_link(self, _coa):
        c = self.campaign()
        yes, no = c.options.all()
        services.finish_view(self.started_view(c, mac=MAC), yes, MAC)
        services.finish_view(self.started_view(c, mac=MAC2), yes, MAC2)
        services.finish_view(self.started_view(c, mac="AA:BB:CC:DD:EE:03"), no, "AA:BB:CC:DD:EE:03")
        self.assertEqual(PollTally.objects.get(option=yes).count, 2)
        self.assertEqual(PollTally.objects.get(option=no).count, 1)
        self.assertEqual(PollTally.objects.get(option=yes).router, self.router)
        # Structural guarantee: nothing ties an answer to a device or a view.
        tally_fields = {f.name for f in PollTally._meta.get_fields()}
        self.assertEqual(tally_fields, {"id", "campaign", "option", "router", "date", "count"})
        view_fields = {f.name for f in AdView._meta.get_fields()}
        self.assertFalse(view_fields & {"option", "answer", "mac", "mac_address", "ip"})
        self.assertFalse({f.name for f in FreeAccess._meta.get_fields()} & {"view", "adview", "device_hash"})

    def test_budget_exhaustion_stops_campaign(self, _coa):
        c = self.campaign(budget="2", price="2")
        first, second = self.started_view(c, mac=MAC), self.started_view(c, mac=MAC2)
        services.finish_view(first, c.options.first(), MAC)
        self.assertEqual(c.remaining_kes, Decimal("0"))
        self.assertIsNone(services.pick_campaign(self.router, services.device_hash(MAC2)))
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(second, c.options.first(), MAC2)
        self.assertEqual(ctx.exception.code, "budget")

    def test_grant_creates_radius_login_bound_to_mac(self, _coa):
        c = self.campaign(free_minutes=20)
        access = services.finish_view(self.started_view(c), c.options.first(), MAC)
        checks = dict(RadCheck.objects.filter(username=access.username).values_list("attribute", "value"))
        self.assertEqual(checks["Cleartext-Password"], access.password)
        self.assertEqual(checks["Calling-Station-Id"], "AA:BB:CC:DD:EE:01")
        self.assertIn("Expiration", checks)
        replies = dict(RadReply.objects.filter(username=access.username).values_list("attribute", "value"))
        self.assertEqual(replies["Session-Timeout"], "1200")
        self.assertAlmostEqual((access.expires_at - timezone.now()).total_seconds(), 1200, delta=5)

    @override_settings(AD_SITE_HOURLY_THRESHOLD=2)
    def test_site_spike_is_flagged_and_not_billed(self, _coa):
        c = self.campaign(budget="100", price="1")
        self.completed_view(c, dhash="a" * 64)
        self.completed_view(c, dhash="b" * 64)
        services.finish_view(self.started_view(c), c.options.first(), MAC)
        view = AdView.objects.get(device_hash=self.dhash)
        self.assertTrue(view.flagged)
        self.assertEqual(c.spent_kes, Decimal("2"))

    def test_expired_free_access_is_removed(self, coa_mock):
        c = self.campaign()
        access = services.finish_view(self.started_view(c), c.options.first(), MAC)
        FreeAccess.objects.filter(pk=access.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(services.end_expired_free_access(), 1)
        self.assertFalse(RadCheck.objects.filter(username=access.username).exists())
        coa_mock.assert_called_once_with(access.username)

    @override_settings(AD_VIEW_RETENTION_DAYS=60)
    def test_old_views_are_purged_but_tallies_kept(self, _coa):
        c = self.campaign()
        services.finish_view(self.started_view(c), c.options.first(), MAC)
        self.completed_view(c, dhash="o" * 64, ago=timedelta(days=61))
        self.assertEqual(services.purge_old_views(), 1)
        self.assertEqual(AdView.objects.count(), 1)
        self.assertEqual(PollTally.objects.get().count, 1)


@override_settings(MIN_REPORT_GROUP=5)
class ReportTests(AdsTestCase):
    def test_report_hides_small_cells(self):
        c = self.campaign()
        yes, no = c.options.all()
        today = timezone.localdate()
        PollTally.objects.create(campaign=c, option=yes, router=self.router, date=today, count=7)
        PollTally.objects.create(campaign=c, option=no, router=self.router, date=today, count=3)
        PollTally.objects.create(campaign=c, option=yes, router=self.other_router, date=today, count=2)
        report = poll_report(c)
        self.assertEqual(report["headers"], ["Site", "Day", "Yes", "No", "Total"])
        rows = {r[0]: r for r in report["rows"]}
        self.assertEqual(rows["shop1"][2:], [7, "<5", 10])
        self.assertEqual(rows["shop2"][2:], ["<5", 0, "<5"])
        self.assertEqual(report["totals"][2:], [9, "<5", 12])

    def test_admin_report_and_csv(self):
        c = self.campaign()
        yes = c.options.first()
        PollTally.objects.create(campaign=c, option=yes, router=self.router, date=timezone.localdate(), count=4)
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.test", "pw-for-tests-only"))
        url = reverse("admin:ads_campaign_report", args=[c.pk])
        html = self.client.get(url).content.decode()
        self.assertIn("Answers by site and day", html)
        csv_text = self.client.get(url, {"format": "csv"}).content.decode()
        self.assertIn("shop1", csv_text)
        self.assertIn("<5", csv_text)
        self.assertNotIn(",4,", csv_text)
        change = self.client.get(reverse("admin:ads_campaign_change", args=[c.pk]))
        self.assertEqual(change.status_code, 200)
        self.assertIn("Completion rate", change.content.decode())


@override_settings(AD_MIN_WATCH_SECONDS=30, FREE_SESSIONS_PER_DEVICE_PER_DAY=2)
@mock.patch("apps.ads.services.coa.disconnect_everywhere")
class PortalFlowTests(AdsTestCase):
    params = {"mac": MAC, "router": "shop1", "link_login": "http://10.5.0.1/login", "ip": "10.5.0.20"}

    def test_full_flow_logs_in_via_router(self, _coa):
        c = self.campaign(free_minutes=20)
        html = self.client.get("/", self.params).content.decode()
        self.assertIn("Watch a 30s ad for free WiFi", html)
        self.assertIn("Pay with M-Pesa", html)
        consent = self.client.get("/free/").content.decode()
        self.assertIn("Sponsored by Acme Water", consent)
        self.assertIn("Pay with M-Pesa instead", consent)
        self.assertIn("total number of answers", consent)
        resp = self.client.post("/free/start/")
        self.assertRedirects(resp, "/free/watch/", fetch_redirect_response=False)
        view = AdView.objects.get()
        self.assertEqual(view.device_hash, self.dhash)
        watch = self.client.get("/free/watch/").content.decode()
        self.assertIn("a.mp4", watch)
        self.assertNotRegex(watch, r"<video[^>]*\scontrols[\s>=]")
        # Too fast: stays on the watch page, nothing granted.
        yes = c.options.first()
        resp = self.client.post("/free/finish/", {"option": yes.pk})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(FreeAccess.objects.exists())
        AdView.objects.filter(pk=view.pk).update(started_at=timezone.now() - timedelta(seconds=31))
        resp = self.client.post("/free/finish/", {"option": yes.pk})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith("http://10.5.0.1/login?username=free"))
        self.assertIn("dst=https%3A%2F%2Fwww.google.com%2F", resp["Location"])
        self.assertEqual(PollTally.objects.get().count, 1)
        # The session's view is used up: finishing again doesn't grant again.
        resp = self.client.post("/free/finish/", {"option": yes.pk})
        self.assertEqual(resp["Location"], "/")
        self.assertEqual(FreeAccess.objects.count(), 1)

    def test_without_mac_no_offer(self, _coa):
        self.campaign()
        html = self.client.get("/", {"router": "shop1"}).content.decode()
        self.assertNotIn("free-btn", html)
        resp = self.client.get("/free/")
        self.assertEqual(resp["Location"], "/")

    def test_rejected_view_shows_mpesa_option(self, _coa):
        c = self.campaign(budget="1", price="1")
        self.client.get("/", self.params)
        self.client.get("/free/")
        self.client.post("/free/start/")
        self.completed_view(c, dhash="z" * 64)  # someone else uses the last of the budget
        AdView.objects.filter(device_hash=self.dhash).update(started_at=timezone.now() - timedelta(seconds=40))
        resp = self.client.post("/free/finish/", {"option": c.options.first().pk})
        self.assertEqual(resp["Location"], "/")
        html = self.client.get("/").content.decode()
        self.assertIn("sponsored session has just ended", html)
        self.assertIn("Pay with M-Pesa", html)

    def test_finish_requires_csrf(self, _coa):
        from django.test import Client
        c = self.campaign()
        client = Client(enforce_csrf_checks=True)
        client.get("/", self.params)
        self.assertEqual(client.post("/free/start/").status_code, 403)
        self.assertFalse(AdView.objects.exists())
        self.assertTrue(c.pk)

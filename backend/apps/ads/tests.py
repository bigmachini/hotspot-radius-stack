from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core import signing
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.customers.models import Customer, Subscription
from apps.plans.models import Plan
from apps.portal.customer import COOKIE, SALT
from apps.radius.models import RadCheck
from apps.radius.services import expiration_value
from apps.routers.models import Router

from . import services
from .models import AdView, Campaign, Sponsor

MAC = "aa:bb:cc:dd:ee:01"


class AdsTestCase(TestCase):
    def setUp(self):
        self.router = Router.objects.create(name="shop1", wg_peer_name="shop1", tunnel_ip="10.8.0.2")
        self.other_router = Router.objects.create(name="shop2", wg_peer_name="shop2", tunnel_ip="10.8.0.3")
        self.sponsor = Sponsor.objects.create(name="Acme Water", kind=Sponsor.Kind.BRAND)
        self.plan = Plan.objects.create(name="1 Hour", slug="ad1h", price_kes=10, duration_minutes=60)
        self.customer, self.sub = self.customer_with_package("254711000001")
        self.other, self.other_sub = self.customer_with_package("254711000002")

    def customer_with_package(self, phone, minutes_left=40):
        customer = Customer.objects.create(phone=phone)
        sub = Subscription.objects.create(customer=customer, plan=self.plan, router=self.router,
                                          expires_at=timezone.now() + timedelta(minutes=minutes_left))
        return customer, sub

    def campaign(self, title="Drink water", budget="100", price="1", **kw):
        kw = {"video": "ads/a.mp4", "video_seconds": 30, **kw}
        return Campaign.objects.create(sponsor=self.sponsor, title=title, budget_kes=Decimal(budget),
                                       price_per_view_kes=Decimal(price),
                                       starts_at=timezone.now() - timedelta(days=30), **kw)

    def completed_view(self, campaign, customer=None, ago=timedelta(0), router=None, flagged=False):
        when = timezone.now() - ago
        return AdView.objects.create(campaign=campaign, customer=customer or self.customer,
                                     router=router or self.router, started_at=when - timedelta(seconds=40),
                                     completed_at=when, status=AdView.Status.COMPLETED, flagged=flagged,
                                     minutes_added=campaign.free_minutes)

    def started_view(self, campaign, customer=None, seconds_ago=40):
        return AdView.objects.create(campaign=campaign, customer=customer or self.customer, router=self.router,
                                     started_at=timezone.now() - timedelta(seconds=seconds_ago))

    def recognise(self, customer=None):
        """What paying or phone + PIN does: the signed My package cookie."""
        customer = customer or self.customer
        self.client.cookies[COOKIE] = signing.get_cookie_signer(salt=COOKIE + SALT).sign(str(customer.pk))


class DeviceHashTests(AdsTestCase):
    def test_hash_ignores_mac_format_and_is_not_the_mac(self):
        dhash = services.device_hash(MAC)
        self.assertEqual(services.device_hash("AA:BB:CC:DD:EE:01"), services.device_hash("aa-bb-cc-dd-ee-01"))
        self.assertEqual(len(dhash), 64)
        self.assertNotIn("aabbccddee01", dhash.lower())
        self.assertIsNone(services.device_hash("not-a-mac"))
        self.assertIsNone(services.device_hash(""))


@override_settings(AD_REPEAT_COOLDOWN_DAYS=7, AD_VIEWS_PER_CUSTOMER_PER_DAY=10)
class SelectionTests(AdsTestCase):
    def test_picks_campaign_with_most_budget_left(self):
        self.campaign("Small", budget="10")
        big = self.campaign("Big", budget="50")
        self.assertEqual(services.pick_campaign(self.router, self.customer), big)

    def test_only_customers_with_an_active_package(self):
        self.campaign()
        self.assertIsNone(services.pick_campaign(self.router, None))
        Subscription.objects.filter(pk=self.sub.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertIsNone(services.pick_campaign(self.router, self.customer))

    def test_skips_campaign_this_customer_saw_within_cooldown(self):
        seen = self.campaign("Seen", budget="50")
        other = self.campaign("Other", budget="10")
        self.completed_view(seen, ago=timedelta(days=3))
        self.assertEqual(services.pick_campaign(self.router, self.customer), other)
        # Another customer still gets the bigger one.
        self.assertEqual(services.pick_campaign(self.router, self.other), seen)

    def test_seen_campaign_comes_back_after_cooldown(self):
        seen = self.campaign("Seen", budget="50")
        self.completed_view(seen, ago=timedelta(days=8))
        self.assertEqual(services.pick_campaign(self.router, self.customer), seen)

    @override_settings(AD_REPEAT_COOLDOWN_DAYS=0)
    def test_cooldown_zero_never_repeats(self):
        seen = self.campaign("Seen", budget="50")
        self.completed_view(seen, ago=timedelta(days=300))
        self.assertIsNone(services.pick_campaign(self.router, self.customer))

    def test_targeting_dates_and_inactive(self):
        elsewhere = self.campaign("Elsewhere", budget="90")
        elsewhere.routers.add(self.other_router)
        self.campaign("Ended", budget="80", ends_at=timezone.now() - timedelta(hours=1))
        self.campaign("Off", budget="70", is_active=False)
        here = self.campaign("Here", budget="5")
        here.routers.add(self.router)
        self.assertEqual(services.pick_campaign(self.router, self.customer), here)
        self.assertEqual(services.pick_campaign(self.other_router, self.customer), elsewhere)
        self.assertIsNone(services.pick_campaign(None, self.customer))  # unknown site: untargeted only

    def test_exclusive_campaign_wins_at_its_site(self):
        self.campaign("Big", budget="90")
        excl = self.campaign("Exclusive", budget="5", exclusive=True)
        excl.routers.add(self.router)
        self.assertEqual(services.pick_campaign(self.router, self.customer), excl)

    def test_targeting_does_not_inflate_spend(self):
        c = self.campaign(budget="3")
        c.routers.add(self.router, self.other_router)
        self.completed_view(c, customer=self.other)
        self.assertEqual(Campaign.objects.with_stats().get(pk=c.pk).remaining, Decimal("2"))

    def test_only_checked_videos_up_to_30s_are_shown(self):
        self.campaign("Link only", video="", video_url="https://wifi.example/a.mp4", video_seconds=None)
        self.campaign("Never measured", video_seconds=None)
        self.campaign("Too long", video_seconds=45)
        self.assertIsNone(services.pick_campaign(self.router, self.customer))
        ok = self.campaign("Short", video_seconds=30.8)
        self.assertEqual(services.pick_campaign(self.router, self.customer), ok)


@override_settings(AD_VIEWS_PER_CUSTOMER_PER_DAY=2, AD_REPEAT_COOLDOWN_DAYS=7)
class FinishTests(AdsTestCase):
    def test_minutes_go_onto_the_active_package(self):
        c = self.campaign(free_minutes=20)
        before = self.sub.expires_at
        sub = services.finish_view(self.started_view(c), self.customer)
        self.assertEqual(sub.pk, self.sub.pk)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.expires_at, before + timedelta(minutes=20))
        view = AdView.objects.get()
        self.assertEqual((view.status, view.subscription, view.minutes_added),
                         (AdView.Status.COMPLETED, self.sub, 20))
        # RADIUS knows the new end time, and the login is the customer's own (no "free" user).
        checks = dict(RadCheck.objects.filter(username=self.customer.radius_username)
                      .values_list("attribute", "value"))
        self.assertEqual(checks["Expiration"], expiration_value(self.sub.expires_at))
        self.assertFalse(RadCheck.objects.filter(username__startswith="free").exists())

    def test_data_cap_is_not_changed(self):
        Subscription.objects.filter(pk=self.sub.pk).update(data_limit_mb=500, rate_limit="1M/2M")
        services.finish_view(self.started_view(self.campaign()), self.customer)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.data_limit_mb, 500)

    def test_package_ending_during_the_ad_adds_nothing(self):
        view = self.started_view(self.campaign())
        Subscription.objects.filter(pk=self.sub.pk).update(expires_at=timezone.now() - timedelta(seconds=5))
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, self.customer)
        self.assertEqual(ctx.exception.code, "no_package")
        view.refresh_from_db()
        self.assertEqual((view.status, view.minutes_added), (AdView.Status.REJECTED, 0))

    def test_daily_cap_per_customer(self):
        a, b, c = self.campaign("A"), self.campaign("B"), self.campaign("C")
        self.completed_view(a)
        self.assertIsNotNone(services.pick_campaign(self.router, self.customer))
        self.completed_view(b)
        self.assertTrue(services.daily_cap_reached(self.customer))
        self.assertIsNone(services.pick_campaign(self.router, self.customer))
        self.assertFalse(services.daily_cap_reached(self.other))
        view = self.started_view(c)  # started before the cap was hit
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, self.customer)
        self.assertEqual(ctx.exception.code, "cap")

    def test_yesterdays_views_do_not_count_toward_cap(self):
        a, b = self.campaign("A"), self.campaign("B")
        self.completed_view(a, ago=timedelta(days=1, hours=1))
        self.completed_view(b, ago=timedelta(days=2))
        self.assertFalse(services.daily_cap_reached(self.customer))

    def test_too_fast_completion_rejected(self):
        view = self.started_view(self.campaign(), seconds_ago=5)
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, self.customer)
        self.assertEqual(ctx.exception.code, "too_fast")
        view.refresh_from_db()
        self.assertEqual(view.status, AdView.Status.STARTED)  # can still finish after waiting

    def test_watch_time_is_the_video_length(self):
        c = self.campaign(video_seconds=11.2)
        self.assertEqual(c.watch_seconds, 12)
        with self.assertRaises(services.Rejected):
            services.finish_view(self.started_view(c, seconds_ago=10), self.customer)
        self.assertTrue(services.finish_view(self.started_view(c, seconds_ago=13), self.customer))

    def test_another_customer_cannot_finish_the_view(self):
        view = self.started_view(self.campaign())
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, self.other)
        self.assertEqual(ctx.exception.code, "expired")

    def test_view_cannot_be_finished_twice(self):
        view = self.started_view(self.campaign())
        services.finish_view(view, self.customer)
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, self.customer)
        self.assertEqual(ctx.exception.code, "used")

    def test_no_mac_ip_or_poll_answer_on_a_view(self):
        view_fields = {f.name for f in AdView._meta.get_fields()}
        self.assertFalse(view_fields & {"option", "answer", "mac", "mac_address", "ip"})

    def test_budget_exhaustion_stops_campaign(self):
        c = self.campaign(budget="2", price="2")
        first, second = self.started_view(c), self.started_view(c, customer=self.other)
        services.finish_view(first, self.customer)
        self.assertEqual(c.remaining_kes, Decimal("0"))
        self.assertIsNone(services.pick_campaign(self.router, self.other))
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(second, self.other)
        self.assertEqual(ctx.exception.code, "budget")

    @override_settings(AD_SITE_HOURLY_THRESHOLD=2)
    def test_site_spike_is_flagged_and_not_billed(self):
        c = self.campaign(budget="100", price="1")
        self.completed_view(c, customer=self.other)
        self.completed_view(c, customer=self.other)
        services.finish_view(self.started_view(c), self.customer)
        self.assertTrue(AdView.objects.get(customer=self.customer).flagged)
        self.assertEqual(c.spent_kes, Decimal("2"))

    @override_settings(AD_VIEW_RETENTION_DAYS=60)
    def test_old_views_are_purged(self):
        c = self.campaign()
        services.finish_view(self.started_view(c), self.customer)
        self.completed_view(c, customer=self.other, ago=timedelta(days=61))
        self.assertEqual(services.purge_old_views(), 1)
        self.assertEqual(AdView.objects.count(), 1)

    @mock.patch("apps.ads.services.coa.disconnect_everywhere")
    def test_old_free_logins_are_still_cleaned_up(self, coa_mock):
        from .models import FreeAccess
        FreeAccess.objects.create(username="freeabc12345", expires_at=timezone.now() - timedelta(minutes=1))
        RadCheck.objects.create(username="freeabc12345", attribute="Cleartext-Password", op=":=", value="x")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(services.end_expired_free_access(), 1)
        self.assertFalse(RadCheck.objects.filter(username="freeabc12345").exists())
        coa_mock.assert_called_once_with("freeabc12345")


class AdminTests(AdsTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.test", "pw-for-tests-only"))

    def test_no_poll_fields_or_report(self):
        c = self.campaign()
        html = self.client.get(reverse("admin:ads_campaign_change", args=[c.pk])).content.decode()
        self.assertIn("Completion rate", html)
        self.assertIn("Minutes added per view", html)
        for gone in ("Poll", "poll_question", "options-TOTAL_FORMS", "video_url"):
            self.assertNotIn(gone, html)

    def test_who_watched_and_what_they_got(self):
        c = self.campaign(free_minutes=20)
        services.finish_view(self.started_view(c), self.customer)
        html = self.client.get(reverse("admin:ads_adview_changelist")).content.decode()
        self.assertIn("254711000001", html)
        self.assertIn("+20 min", html)
        html = self.client.get(reverse("admin:customers_customer_change", args=[self.customer.pk])).content.decode()
        self.assertIn("ads watched", html.lower())
        html = self.client.get(reverse("admin:customers_subscription_changelist")).content.decode()
        self.assertIn("Ad minutes", html)
        self.assertIn("+20", html)
        self.assertNotIn("ads_freeaccess", self.client.get(reverse("admin:index")).content.decode())


@override_settings(AD_VIEWS_PER_CUSTOMER_PER_DAY=2)
@mock.patch("apps.ads.services.coa.disconnect_everywhere")
class PortalFlowTests(AdsTestCase):
    params = {"mac": MAC, "router": "shop1", "link_login": "http://10.5.0.1/login", "ip": "10.5.0.20"}

    def test_strangers_and_expired_customers_get_no_ad(self, _coa):
        self.campaign()
        html = self.client.get("/", self.params).content.decode()
        self.assertNotIn("ad-btn", html)
        self.assertEqual(self.client.get("/free/")["Location"], "/")
        self.assertContains(self.client.get("/"), "Buy a package with M-Pesa first")
        self.recognise()
        Subscription.objects.filter(pk=self.sub.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertNotIn("ad-btn", self.client.get("/", self.params).content.decode())
        self.assertNotIn("ad-btn", self.client.get("/me/").content.decode())

    def test_full_flow_adds_time_and_reconnects(self, coa_mock):
        self.campaign(free_minutes=20)
        self.recognise()
        before = self.sub.expires_at
        self.assertEqual(self.client.get("/", self.params).status_code, 302)  # straight back online
        html = self.client.get("/").content.decode()  # the router details stay in the session
        self.assertIn("Get +20 min on your package", html)
        self.assertIn("Get +20 min on your package", self.client.get("/me/").content.decode())
        consent = self.client.get("/free/").content.decode()
        self.assertIn("Sponsored by Acme Water", consent)
        self.assertIn("add 20 minutes to your package", consent)
        resp = self.client.post("/free/start/")
        self.assertRedirects(resp, "/free/watch/", fetch_redirect_response=False)
        view = AdView.objects.get()
        self.assertEqual((view.customer, view.device_hash), (self.customer, services.device_hash(MAC)))
        watch = self.client.get("/free/watch/").content.decode()
        self.assertNotRegex(watch, r"<video[^>]*\scontrols[\s>=]")
        self.assertIn("adPlayer.begin(30)", watch)
        # Too fast: stays on the watch page, nothing added.
        self.assertEqual(self.client.post("/free/finish/").status_code, 400)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.expires_at, before)
        AdView.objects.filter(pk=view.pk).update(started_at=timezone.now() - timedelta(seconds=31))
        resp = self.client.post("/free/finish/")
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.expires_at, before + timedelta(minutes=20))
        # The phone is disconnected and logged straight back in with its own phone and PIN.
        coa_mock.assert_called_once_with(self.customer.radius_username)
        self.assertTrue(resp["Location"].startswith(
            f"http://10.5.0.1/login?username={self.customer.radius_username}&password={self.sub.radius_password}"))
        self.assertIn("dst=http%3A%2F%2Ftestserver%2Fme%2F", resp["Location"])
        self.assertContains(self.client.get("/me/"), "we added 20 min")
        # The view is used up: finishing again adds nothing.
        self.assertEqual(self.client.post("/free/finish/")["Location"], "/me/")
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.expires_at, before + timedelta(minutes=20))

    def test_off_the_wifi_time_is_added_without_reconnecting(self, coa_mock):
        self.campaign(free_minutes=20)
        self.recognise()
        self.client.get("/free/")
        self.client.post("/free/start/")
        AdView.objects.update(started_at=timezone.now() - timedelta(seconds=31))
        resp = self.client.post("/free/finish/")
        self.assertEqual(resp["Location"], "/me/")
        coa_mock.assert_not_called()
        self.assertEqual(AdView.objects.get().minutes_added, 20)

    def test_rejected_view_explains(self, _coa):
        c = self.campaign(budget="1", price="1")
        self.recognise()
        self.client.get("/", self.params)
        self.client.get("/free/")
        self.client.post("/free/start/")
        self.completed_view(c, customer=self.other)  # someone else uses the last of the budget
        AdView.objects.filter(customer=self.customer).update(started_at=timezone.now() - timedelta(seconds=40))
        resp = self.client.post("/free/finish/")
        self.assertEqual(resp["Location"], "/me/")
        self.assertContains(self.client.get("/me/"), "sponsored offer has just ended")

    def test_start_requires_csrf(self, _coa):
        from django.test import Client
        self.campaign()
        client = Client(enforce_csrf_checks=True)
        client.cookies[COOKIE] = signing.get_cookie_signer(salt=COOKIE + SALT).sign(str(self.customer.pk))
        client.get("/", self.params)
        self.assertEqual(client.post("/free/start/").status_code, 403)
        self.assertFalse(AdView.objects.exists())


def fake_mp4(seconds: float, version: int = 0, moov_last: bool = False, timescale: int = 1000) -> bytes:
    """A minimal MP4: ftyp, mdat and moov > mvhd with the given length."""
    import struct

    def box(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(data), kind) + data

    duration = int(seconds * timescale)
    if version == 1:
        mvhd = bytes([1, 0, 0, 0]) + struct.pack(">QQIQ", 0, 0, timescale, duration) + bytes(80)
    else:
        mvhd = bytes([0, 0, 0, 0]) + struct.pack(">IIII", 0, 0, timescale, duration) + bytes(80)
    moov = box(b"moov", box(b"mvhd", mvhd))
    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2avc1mp41")
    payload = bytes(5000)
    mdat = struct.pack(">I4sQ", 1, b"mdat", 16 + len(payload)) + payload  # 64-bit size
    return ftyp + (mdat + moov if moov_last else moov + mdat)


class VideoLengthTests(AdsTestCase):
    def test_reads_duration_from_mp4_header(self):
        import io

        from .video import VideoError, mp4_duration
        self.assertAlmostEqual(mp4_duration(io.BytesIO(fake_mp4(25))), 25)
        self.assertAlmostEqual(mp4_duration(io.BytesIO(fake_mp4(372.5, version=1, moov_last=True))), 372.5)
        self.assertAlmostEqual(mp4_duration(io.BytesIO(fake_mp4(30, timescale=90000))), 30)
        for junk in (b"", b"not a video at all", fake_mp4(10)[:40]):
            with self.assertRaises(VideoError):
                mp4_duration(io.BytesIO(junk))

    def upload_campaign(self, data: bytes, name="ad.mp4"):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return Campaign(sponsor=self.sponsor, title="Upload", budget_kes=10,
                        price_per_view_kes=1, video=SimpleUploadedFile(name, data, "video/mp4"))

    @override_settings(AD_MAX_VIDEO_SECONDS=30)
    def test_short_video_accepted_and_measured(self):
        for seconds in (12, 30, 30.9):  # up to 1 s over is encoder rounding
            c = self.upload_campaign(fake_mp4(seconds))
            c.full_clean()
            self.assertAlmostEqual(c.video_seconds, seconds, places=1)
            self.assertEqual(c.video_bytes, len(fake_mp4(seconds)))

    @override_settings(AD_MAX_VIDEO_SECONDS=30)
    def test_long_video_rejected(self):
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError) as ctx:
            self.upload_campaign(fake_mp4(372, moov_last=True)).full_clean()
        self.assertEqual(ctx.exception.message_dict["video"],
                         ["Video must be 30 seconds or shorter. This one is 6 min 12 s; trim it first."])
        with self.assertRaises(ValidationError):
            self.upload_campaign(fake_mp4(32)).full_clean()

    def test_unreadable_or_wrong_type_rejected(self):
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError) as ctx:
            self.upload_campaign(b"this is not an mp4").full_clean()
        self.assertIn("couldn't read this video's length", ctx.exception.message_dict["video"][0])
        with self.assertRaises(ValidationError) as ctx:
            self.upload_campaign(fake_mp4(10), name="ad.webm").full_clean()
        self.assertIn("video", ctx.exception.message_dict)

    @override_settings(AD_MAX_VIDEO_SECONDS=30, AD_VIDEO_WARN_MB=0.001)
    def test_admin_upload_rejects_long_and_warns_on_size(self):
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.test", "pw-for-tests-only"))
        now = timezone.localtime()
        with tempfile.TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            def post(data):
                return self.client.post(reverse("admin:ads_campaign_add"), {
                    "sponsor": self.sponsor.pk, "title": "Admin upload",
                    "video": SimpleUploadedFile("ad.mp4", data, "video/mp4"),
                    "budget_kes": "10", "price_per_view_kes": "1", "free_minutes": "20",
                    "starts_at_0": now.strftime("%Y-%m-%d"), "starts_at_1": now.strftime("%H:%M:%S"),
                    "is_active": "on",
                }, follow=True)
            resp = post(fake_mp4(372))
            self.assertContains(resp, "Video must be 30 seconds or shorter. This one is 6 min 12 s")
            self.assertFalse(Campaign.objects.filter(title="Admin upload").exists())
            resp = post(fake_mp4(20))
            c = Campaign.objects.get(title="Admin upload")
            self.assertEqual(c.video_seconds, 20)
            self.assertTrue(any("loads much faster" in str(m) for m in resp.context["messages"]))
            self.assertContains(self.client.get(reverse("admin:ads_campaign_changelist")), "20 s")


class WatchPageTests(AdsTestCase):
    def setUp(self):
        super().setUp()
        self.recognise()
        self.client.get("/", {"mac": MAC, "router": "shop1"})

    def test_watch_page_has_error_message_and_tap_to_play(self):
        self.campaign()
        self.client.get("/free/")
        self.client.post("/free/start/")
        html = self.client.get("/free/watch/").content.decode()
        self.assertIn("The ad couldn't load.", html)
        self.assertIn("Tap to play", html)
        self.assertNotIn("M-Pesa", html)

    def test_consent_page_starts_the_video_in_the_tap(self):
        self.campaign()
        html = self.client.get("/free/").content.decode()
        self.assertIn('id="ad"', html)
        self.assertIn("a.mp4", html)
        self.assertIn("webkit-playsinline", html)
        self.assertNotRegex(html, r"<video[^>]*\sautoplay")  # nothing plays before consent
        resp = self.client.post("/free/start/", HTTP_X_AD_START="1")
        self.assertEqual(resp.json(), {"ok": True, "wait": 30})
        self.assertEqual(AdView.objects.count(), 1)
        watch = self.client.get("/free/watch/").content.decode()  # reload still works
        self.assertIn("adPlayer.begin(30)", watch)
        self.assertRegex(watch, r"<video[^>]*\sautoplay")
        self.assertIn("done.submit()", watch)  # minutes claimed automatically

    def test_refused_start_by_fetch_keeps_the_message(self):
        resp = self.client.post("/free/start/", HTTP_X_AD_START="1")
        self.assertEqual(resp.json(), {"ok": False, "next": "/me/"})
        self.assertFalse(AdView.objects.exists())
        self.assertContains(self.client.get("/me/"), "Please start again")

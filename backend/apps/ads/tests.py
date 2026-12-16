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
from .models import AdView, Campaign, FreeAccess, Sponsor

MAC = "aa:bb:cc:dd:ee:01"
MAC2 = "AA-BB-CC-DD-EE-02"


class AdsTestCase(TestCase):
    def setUp(self):
        self.router = Router.objects.create(name="shop1", wg_peer_name="shop1", tunnel_ip="10.8.0.2")
        self.other_router = Router.objects.create(name="shop2", wg_peer_name="shop2", tunnel_ip="10.8.0.3")
        self.sponsor = Sponsor.objects.create(name="Acme Water", kind=Sponsor.Kind.BRAND)
        self.dhash = services.device_hash(MAC)

    def campaign(self, title="Drink water", budget="100", price="1", **kw):
        kw = {"video": "ads/a.mp4", "video_seconds": 30, **kw}
        return Campaign.objects.create(sponsor=self.sponsor, title=title, budget_kes=Decimal(budget),
                                       price_per_view_kes=Decimal(price),
                                       starts_at=timezone.now() - timedelta(days=30), **kw)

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


@override_settings(FREE_SESSIONS_PER_DEVICE_PER_DAY=2, AD_REPEAT_COOLDOWN_DAYS=7)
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
            services.finish_view(view, MAC)
        self.assertEqual(ctx.exception.code, "cap")
        view.refresh_from_db()
        self.assertEqual(view.status, AdView.Status.REJECTED)

    def test_yesterdays_views_do_not_count_toward_cap(self, _coa):
        a, b = self.campaign("A"), self.campaign("B")
        self.completed_view(a, ago=timedelta(days=1, hours=1))
        self.completed_view(b, ago=timedelta(days=2))
        self.assertFalse(services.daily_cap_reached(self.dhash))

    def test_too_fast_completion_rejected(self, _coa):
        c = self.campaign()
        view = self.started_view(c, seconds_ago=5)
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, MAC)
        self.assertEqual(ctx.exception.code, "too_fast")
        view.refresh_from_db()
        self.assertEqual(view.status, AdView.Status.STARTED)  # can still finish after waiting
        self.assertFalse(FreeAccess.objects.exists())

    def test_watch_time_is_the_video_length(self, _coa):
        c = self.campaign(video_seconds=11.2)
        self.assertEqual(c.watch_seconds, 12)
        with self.assertRaises(services.Rejected):
            services.finish_view(self.started_view(c, seconds_ago=10), MAC)
        self.assertTrue(services.finish_view(self.started_view(c, mac=MAC2, seconds_ago=13), MAC2))

    def test_only_checked_videos_up_to_30s_are_shown(self, _coa):
        self.campaign("Link only", video="", video_url="https://wifi.example/a.mp4", video_seconds=None)
        self.campaign("Never measured", video_seconds=None)
        self.campaign("Too long", video_seconds=45)
        self.assertIsNone(services.pick_campaign(self.router, self.dhash))
        ok = self.campaign("Short", video_seconds=30.8)
        self.assertEqual(services.pick_campaign(self.router, self.dhash), ok)

    def test_other_device_cannot_finish_view(self, _coa):
        c = self.campaign()
        view = self.started_view(c, mac=MAC)
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, MAC2)
        self.assertEqual(ctx.exception.code, "device")

    def test_view_cannot_be_finished_twice(self, _coa):
        c = self.campaign()
        view = self.started_view(c)
        services.finish_view(view, MAC)
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(view, MAC)
        self.assertEqual(ctx.exception.code, "used")

    def test_nothing_links_a_view_to_a_device_or_login(self, _coa):
        view_fields = {f.name for f in AdView._meta.get_fields()}
        self.assertFalse(view_fields & {"option", "answer", "mac", "mac_address", "ip"})
        self.assertFalse({f.name for f in FreeAccess._meta.get_fields()} & {"view", "adview", "device_hash"})

    def test_budget_exhaustion_stops_campaign(self, _coa):
        c = self.campaign(budget="2", price="2")
        first, second = self.started_view(c, mac=MAC), self.started_view(c, mac=MAC2)
        services.finish_view(first, MAC)
        self.assertEqual(c.remaining_kes, Decimal("0"))
        self.assertIsNone(services.pick_campaign(self.router, services.device_hash(MAC2)))
        with self.assertRaises(services.Rejected) as ctx:
            services.finish_view(second, MAC2)
        self.assertEqual(ctx.exception.code, "budget")

    def test_grant_creates_radius_login_bound_to_mac(self, _coa):
        c = self.campaign(free_minutes=20)
        access = services.finish_view(self.started_view(c), MAC)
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
        services.finish_view(self.started_view(c), MAC)
        view = AdView.objects.get(device_hash=self.dhash)
        self.assertTrue(view.flagged)
        self.assertEqual(c.spent_kes, Decimal("2"))

    def test_expired_free_access_is_removed(self, coa_mock):
        c = self.campaign()
        access = services.finish_view(self.started_view(c), MAC)
        FreeAccess.objects.filter(pk=access.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(services.end_expired_free_access(), 1)
        self.assertFalse(RadCheck.objects.filter(username=access.username).exists())
        coa_mock.assert_called_once_with(access.username)

    @override_settings(AD_VIEW_RETENTION_DAYS=60)
    def test_old_views_are_purged(self, _coa):
        c = self.campaign()
        services.finish_view(self.started_view(c), MAC)
        self.completed_view(c, dhash="o" * 64, ago=timedelta(days=61))
        self.assertEqual(services.purge_old_views(), 1)
        self.assertEqual(AdView.objects.count(), 1)


class CampaignAdminTests(AdsTestCase):
    def test_no_poll_fields_or_report(self):
        c = self.campaign()
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.test", "pw-for-tests-only"))
        html = self.client.get(reverse("admin:ads_campaign_change", args=[c.pk])).content.decode()
        self.assertIn("Completion rate", html)
        for gone in ("Poll", "poll_question", "options-TOTAL_FORMS", "video_url"):
            self.assertNotIn(gone, html)


@override_settings(FREE_SESSIONS_PER_DEVICE_PER_DAY=2)
@mock.patch("apps.ads.services.coa.disconnect_everywhere")
class PortalFlowTests(AdsTestCase):
    params = {"mac": MAC, "router": "shop1", "link_login": "http://10.5.0.1/login", "ip": "10.5.0.20"}

    def test_full_flow_logs_in_via_router(self, _coa):
        self.campaign(free_minutes=20)
        html = self.client.get("/", self.params).content.decode()
        self.assertIn("Watch 30s ad", html)
        self.assertIn("Pay with M-Pesa", html)
        consent = self.client.get("/free/").content.decode()
        self.assertIn("Sponsored by Acme Water", consent)
        self.assertIn("Pay with M-Pesa instead", consent)
        self.assertIn("Watch a 30-second ad", consent)
        self.assertNotIn("question", consent)
        resp = self.client.post("/free/start/")
        self.assertRedirects(resp, "/free/watch/", fetch_redirect_response=False)
        view = AdView.objects.get()
        self.assertEqual(view.device_hash, self.dhash)
        watch = self.client.get("/free/watch/").content.decode()
        self.assertIn("a.mp4", watch)
        self.assertNotRegex(watch, r"<video[^>]*\scontrols[\s>=]")
        self.assertIn("adPlayer.begin(30)", watch)
        self.assertNotIn("question", watch)
        # Too fast: stays on the watch page, nothing granted.
        resp = self.client.post("/free/finish/")
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(FreeAccess.objects.exists())
        AdView.objects.filter(pk=view.pk).update(started_at=timezone.now() - timedelta(seconds=31))
        resp = self.client.post("/free/finish/")
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith("http://10.5.0.1/login?username=free"))
        self.assertIn("dst=http%3A%2F%2Ftestserver%2Fme%2F", resp["Location"])  # lands on My package
        # My package shows the free time left in this browser, without a phone or PIN.
        me = self.client.get("/me/").content.decode()
        self.assertIn("Free WiFi from the ad: 20 min left", me)
        # The session's view is used up: finishing again doesn't grant again.
        resp = self.client.post("/free/finish/")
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
        resp = self.client.post("/free/finish/")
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
    def test_watch_page_has_error_message_and_tap_to_play(self):
        self.campaign()
        self.client.get("/", {"mac": MAC, "router": "shop1"})
        self.client.get("/free/")
        self.client.post("/free/start/")
        html = self.client.get("/free/watch/").content.decode()
        self.assertIn("The ad couldn't load.", html)
        self.assertIn("Tap to play", html)
        self.assertIn("Pay with M-Pesa instead", html)

    def test_consent_page_starts_the_video_in_the_tap(self):
        self.campaign()
        self.client.get("/", {"mac": MAC, "router": "shop1"})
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

    def test_refused_start_by_fetch_keeps_the_message(self):
        self.client.get("/", {"mac": MAC, "router": "shop1"})
        resp = self.client.post("/free/start/", HTTP_X_AD_START="1")
        self.assertEqual(resp.json(), {"ok": False, "next": "/"})
        self.assertFalse(AdView.objects.exists())
        self.assertContains(self.client.get("/"), "Please start again")

    def test_mpesa_only_before_the_ad_and_minutes_claimed_automatically(self):
        self.campaign()
        self.client.get("/", {"mac": MAC, "router": "shop1"})
        offer = self.client.get("/free/").content.decode()
        before_player = offer.split('id="player"')[0]
        self.assertIn("Pay with M-Pesa instead", before_player)  # on the consent card
        self.client.post("/free/start/")
        watch = self.client.get("/free/watch/").content.decode()
        # Once watching, M-Pesa is offered only inside the "couldn't load" box.
        self.assertEqual(watch.count("Pay with M-Pesa instead"), 1)
        self.assertLess(watch.index('id="ad-error"'), watch.index("Pay with M-Pesa instead"))
        self.assertIn("done.submit()", watch)

class FreeTimeOnMyPackageTests(AdsTestCase):
    def test_other_browsers_get_an_explanation(self):
        html = self.client.get("/me/").content.decode()
        self.assertNotIn('id="free-wifi"', html)
        self.assertIn("Free WiFi from an ad has no PIN", html)

    def test_expired_free_time_is_not_shown(self):
        session = self.client.session
        session["free_wifi"] = timezone.now().timestamp() - 5
        session.save()
        html = self.client.get("/me/").content.decode()
        self.assertNotIn('id="free-wifi"', html)

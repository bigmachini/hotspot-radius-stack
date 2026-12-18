"""New customers get extra minutes on their first paid package."""
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings

from apps.customers.services import activate_from_payment
from apps.payments.models import Payment
from apps.payments.tasks import SMS_MAX_CHARS, receipt_text
from apps.plans.models import Plan


@override_settings(NEW_CUSTOMER_BONUS_MINUTES=30)
@mock.patch("apps.customers.services.provision_user")
class WelcomeBonusTests(TestCase):
    def setUp(self):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            self.plan = Plan.objects.create(name="1 Hour", slug="wb1", price_kes=10, duration_minutes=60)
        self.n = 0

    def pay(self, phone="254711000111"):
        self.n += 1
        return Payment.objects.create(phone=phone, plan=self.plan, amount=10, status=Payment.Status.SUCCESS,
                                      checkout_request_id=f"ws_wb{self.n}", mpesa_receipt=f"TST{self.n:05d}")

    def length(self, sub):
        return round((sub.expires_at - sub.starts_at) / timedelta(minutes=1))

    def test_first_purchase_gets_the_bonus(self, _prov):
        sub = activate_from_payment(self.pay())
        self.assertEqual(sub.bonus_minutes, 30)
        self.assertEqual(self.length(sub), 90)

    def test_second_purchase_does_not(self, _prov):
        first = activate_from_payment(self.pay())
        second = activate_from_payment(self.pay())
        self.assertEqual(second.bonus_minutes, 0)
        self.assertEqual(second.expires_at - first.expires_at, timedelta(minutes=60))  # stacked, no second bonus

    def test_repeated_callback_gives_it_once(self, _prov):
        payment = self.pay()
        a = activate_from_payment(payment)
        b = activate_from_payment(payment)
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(b.bonus_minutes, 30)

    def test_someone_who_paid_before_is_not_new(self, _prov):
        Payment.objects.create(phone="254711000111", plan=self.plan, amount=10, status=Payment.Status.SUCCESS,
                               checkout_request_id="ws_old")
        self.assertEqual(activate_from_payment(self.pay()).bonus_minutes, 0)

    def test_long_packages_get_no_bonus_and_use_up_the_first_purchase(self, _prov):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            week = Plan.objects.create(name="7 Days", slug="wb7", price_kes=250, duration_minutes=7 * 24 * 60)
        payment = self.pay()
        payment.plan = week
        payment.save()
        self.assertEqual(activate_from_payment(payment).bonus_minutes, 0)
        self.assertEqual(activate_from_payment(self.pay()).bonus_minutes, 0)  # no longer a first purchase

    def test_a_day_long_package_still_qualifies(self, _prov):
        with mock.patch("apps.plans.signals.sync_plan_group"):
            day = Plan.objects.create(name="24 Hours", slug="wb24", price_kes=50, duration_minutes=24 * 60)
        payment = self.pay()
        payment.plan = day
        payment.save()
        self.assertEqual(activate_from_payment(payment).bonus_minutes, 30)

    @override_settings(NEW_CUSTOMER_BONUS_MINUTES=0)
    def test_zero_turns_it_off(self, _prov):
        sub = activate_from_payment(self.pay())
        self.assertEqual((sub.bonus_minutes, self.length(sub)), (0, 60))

    def test_sms_always_mentions_it_and_stays_one_sms(self, _prov):
        sub = activate_from_payment(self.pay())
        text = receipt_text(sub, "ULI2A7LRJI")
        self.assertLessEqual(len(text), SMS_MAX_CHARS)
        for part in ("+30min bonus", "Ref ULI2A7LRJI", sub.radius_password, "Top up:"):
            self.assertIn(part, text)
        # Worst case: a long package name and receipt. The bonus, PIN and expiry stay.
        sub.plan.name = "Unlimited Weekend Super Saver Family Bundle Plus"
        text = receipt_text(sub, "ULI2A7LRJIXYZ")
        self.assertLessEqual(len(text), SMS_MAX_CHARS)
        for part in ("+30min bonus", sub.radius_password, "till "):
            self.assertIn(part, text)

    def test_sms_without_bonus_is_unchanged(self, _prov):
        sub = activate_from_payment(self.pay())
        sub.bonus_minutes = 0
        text = receipt_text(sub, "ULI2A7LRJI")
        self.assertNotIn("bonus", text)
        self.assertIn(" active until ", text)
        self.assertIn("Ref ULI2A7LRJI", text)


@override_settings(NEW_CUSTOMER_BONUS_MINUTES=30)
class WelcomeBonusPageTests(TestCase):
    def test_bundles_page_tells_new_visitors(self):
        html = self.client.get("/").content.decode()
        self.assertIn("New here? Get 30 extra minutes on your first package (up to 1 day).", html)

    @override_settings(NEW_CUSTOMER_BONUS_MINUTES=0)
    def test_hidden_when_off(self):
        self.assertNotIn('id="welcome-bonus"', self.client.get("/").content.decode())

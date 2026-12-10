from django.db import models


class Payment(models.Model):
    """One M-Pesa STK push attempt."""

    class Status(models.TextChoices):
        PENDING = "pending"
        SUCCESS = "success"
        FAILED = "failed"
        CANCELLED = "cancelled", "Cancelled by customer"
        TIMEOUT = "timeout"

    phone = models.CharField(max_length=12, db_index=True)
    plan = models.ForeignKey("plans.Plan", on_delete=models.PROTECT, related_name="payments")
    router = models.ForeignKey("routers.Router", on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="payments")
    mac_address = models.CharField(max_length=17, blank=True)
    amount = models.PositiveIntegerField()

    merchant_request_id = models.CharField(max_length=64, blank=True)
    checkout_request_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING,
                              db_index=True)
    # Daraja result codes are usually numeric ("0", "1032") but can be strings ("GV50113").
    result_code = models.CharField(max_length=20, null=True, blank=True)
    result_desc = models.CharField(max_length=255, blank=True)
    mpesa_receipt = models.CharField(max_length=20, blank=True, db_index=True)
    paid_amount = models.PositiveIntegerField(null=True, blank=True)
    transaction_date = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.phone} KES {self.amount} {self.status}"


class MpesaCallback(models.Model):
    """Raw Daraja callback body, kept for auditing and disputes."""
    payment = models.ForeignKey(Payment, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="callbacks")
    checkout_request_id = models.CharField(max_length=64, blank=True, db_index=True)
    body = models.JSONField()
    remote_addr = models.GenericIPAddressField(null=True, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_at"]


class SmsMessage(models.Model):
    """Log of SMS sent to customers.

    The text contains the PIN, so it isn't copied here: `text` rebuilds it from the subscription.
    """

    class Status(models.TextChoices):
        QUEUED = "queued"
        SENT = "sent"  # accepted by the provider
        FAILED = "failed"
        DELIVERED = "delivered"
        UNDELIVERED = "undelivered"

    subscription = models.ForeignKey("customers.Subscription", on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="sms_messages")
    phone = models.CharField(max_length=12, db_index=True)
    template = models.CharField(max_length=20)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    unique_id = models.CharField("provider message ID", max_length=100, blank=True)
    error = models.CharField(max_length=255, blank=True)
    delivery_status = models.CharField(max_length=50, blank=True)
    delivery_status_desc = models.CharField("delivery description", max_length=255, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "SMS message"

    def __str__(self):
        return f"{self.phone} {self.template} {self.status}"

    @property
    def text(self) -> str:
        """The message, or "" if its subscription has been deleted."""
        from .tasks import subscription_receipt
        return subscription_receipt(self.subscription) if self.subscription and self.template == "receipt" else ""

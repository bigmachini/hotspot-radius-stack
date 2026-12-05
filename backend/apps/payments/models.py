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

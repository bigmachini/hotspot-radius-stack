from django.db import models
from django.utils import timezone


class RouterCheck(models.Model):
    """One health reading of a router, taken every few minutes by the worker over WireGuard."""
    router = models.ForeignKey("routers.Router", on_delete=models.CASCADE, related_name="checks")
    checked_at = models.DateTimeField(auto_now_add=True, db_index=True)
    reachable = models.BooleanField(default=False)
    error = models.CharField(max_length=255, blank=True)
    uptime_seconds = models.PositiveIntegerField(null=True, blank=True)
    cpu_load = models.PositiveSmallIntegerField("processor %", null=True, blank=True)
    free_memory = models.BigIntegerField(null=True, blank=True)
    total_memory = models.BigIntegerField(null=True, blank=True)
    version = models.CharField(max_length=40, blank=True)
    active_users = models.PositiveIntegerField("logged in", null=True, blank=True)
    unpaid_devices = models.PositiveIntegerField("not logged in", null=True, blank=True)
    internet_loss = models.PositiveSmallIntegerField("internet packet loss %", null=True, blank=True)
    # {"ether1": true, "ether2": false, ...}: whether each port has a working link.
    ports = models.JSONField(default=dict, blank=True)
    # The router's own RADIUS counters (/radius monitor). They only grow until it restarts,
    # so alerts compare them with the previous check.
    radius_timeouts = models.PositiveIntegerField("login server timeouts", null=True, blank=True)
    radius_rejects = models.PositiveIntegerField("logins refused", null=True, blank=True)
    # On the first failed check of an outage: the router's open sessions as last reported,
    # {acctuniqueid: [bytes, "update time"]}, to tell afterwards whether data kept flowing.
    sessions = models.JSONField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["-checked_at"]
        indexes = [models.Index(fields=["router", "-checked_at"])]

    def __str__(self):
        state = "up" if self.reachable else "unreachable"
        return f"{self.router.name} {state} at {timezone.localtime(self.checked_at):%Y-%m-%d %H:%M}"


class Alert(models.Model):
    """A problem found by the checks. Stays open until the problem clears."""

    class Kind(models.TextChoices):
        OFFLINE = "offline", "Router offline"
        RESTARTED = "restarted", "Router restarted"
        PORT_DOWN = "port_down", "Port disconnected"
        CPU_HIGH = "cpu_high", "Processor overloaded"
        INTERNET_LOSS = "internet_loss", "Internet losing packets"
        RADIUS_STALE = "radius_stale", "Usage not reaching the server"
        RADIUS_TIMEOUTS = "radius_timeouts", "Login server not answering"
        LOGIN_FAILURES = "login_failures", "Many logins refused"

    class Severity(models.TextChoices):
        CRITICAL = "critical"
        WARNING = "warning"
        INFO = "info"

    router = models.ForeignKey("routers.Router", on_delete=models.CASCADE, related_name="alerts")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    # Tells apart alerts of one kind, such as the port name for PORT_DOWN.
    subject = models.CharField(max_length=40, blank=True)
    severity = models.CharField(max_length=10, choices=Severity.choices, default=Severity.WARNING)
    message = models.TextField()
    opened_at = models.DateTimeField(auto_now_add=True, db_index=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    notified = models.BooleanField(default=False, help_text="An email or SMS went out when it opened.")

    class Meta:
        ordering = ["-opened_at"]
        constraints = [
            models.UniqueConstraint(fields=["router", "kind", "subject"], condition=models.Q(resolved_at=None),
                                    name="one_open_alert_per_problem"),
        ]

    def __str__(self):
        return f"{self.router.name}: {self.get_kind_display()}"

    @property
    def is_open(self):
        return self.resolved_at is None


class Report(models.Model):
    """A written summary of a day or a week, by Claude when ANTHROPIC_API_KEY is set."""

    class Period(models.TextChoices):
        DAILY = "daily"
        WEEKLY = "weekly"

    period = models.CharField(max_length=10, choices=Period.choices)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    text = models.TextField()
    facts = models.JSONField(default=dict, help_text="The figures the report was written from.")
    written_by = models.CharField(max_length=60, blank=True, help_text="Claude model, or empty for the plain version.")
    error = models.CharField(max_length=255, blank=True)
    emailed = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.get_period_display()} report {timezone.localtime(self.ends_at):%Y-%m-%d}"


class Outage(models.Model):
    """A router that didn't answer for a while. Customers whose package ran through it get the time back."""

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting (recently back online)"
        CREDITED = "credited", "Time given back"
        HELD = "held", "Not given automatically"
        UNDONE = "undone", "Given back, then undone"

    router = models.ForeignKey("routers.Router", on_delete=models.CASCADE, related_name="outages")
    started_at = models.DateTimeField(help_text="Last check that got an answer before the outage")
    ended_at = models.DateTimeField(help_text="First check that got an answer again")
    restarted = models.BooleanField("router restarted (power cut)", default=False)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    note = models.CharField(max_length=255, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]
        constraints = [models.UniqueConstraint(fields=["router", "started_at"], name="one_outage_per_start")]

    def __str__(self):
        start, end = timezone.localtime(self.started_at), timezone.localtime(self.ended_at)
        return f"{self.router.name} offline {start:%d %b %H:%M}–{end:%H:%M}"

    @property
    def duration(self):
        return self.ended_at - self.started_at


class TimeCredit(models.Model):
    """Time added to one customer's package for one outage."""
    outage = models.ForeignKey(Outage, on_delete=models.CASCADE, related_name="credits")
    subscription = models.ForeignKey("customers.Subscription", on_delete=models.CASCADE, related_name="time_credits")
    minutes = models.PositiveIntegerField()
    expires_before = models.DateTimeField()
    expires_after = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    seen_at = models.DateTimeField("shown to the customer", null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["outage", "subscription"], name="one_credit_per_outage")]

    def __str__(self):
        return f"{self.minutes} min for {self.subscription.customer}"

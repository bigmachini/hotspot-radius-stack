from django.contrib import admin, messages
from django.db.models import OuterRef, Q, Subquery, Sum
from django.utils import timezone
from unfold.admin import ModelAdmin, TabularInline

from apps.routers.access import RouterScopedAdmin, scope, sees_everything

from apps.ads.models import AdView
from apps.plans.models import data_label
from apps.routers.models import Router

from .models import Customer, Subscription
from .services import end_subscription


def _paid(sub):
    """What the customer was charged (the router's price), not the package's default."""
    return sub.payment.amount if sub.payment_id else "Free"


class SubscriptionInline(TabularInline):
    model = Subscription
    extra = 0
    fields = ("plan", "router", "paid", "starts_at", "expires_at", "status")
    readonly_fields = fields
    can_delete = False
    show_change_link = True

    @admin.display(description="Paid (KES)")
    def paid(self, obj):
        return _paid(obj)

    def get_queryset(self, request):  # a site manager sees only purchases at their routers
        return scope(super().get_queryset(request), request.user)


class AdViewInline(TabularInline):
    """Ads the customer watched for extra minutes."""
    model = AdView
    verbose_name = "ad watched"
    verbose_name_plural = "ads watched (minutes added to the package)"
    extra = 0
    fields = ("completed_at", "campaign", "router", "minutes_added", "subscription")
    readonly_fields = fields
    can_delete = False

    def get_queryset(self, request):
        qs = super().get_queryset(request).filter(status="completed").select_related("campaign", "router")
        return scope(qs, request.user)


def _router_of(order, user):
    """Name of the router of the customer's first ("created_at") or last ("-created_at") purchase.
    A site manager only sees their own routers here, never another site's name."""
    subs = scope(Subscription.objects.filter(customer=OuterRef("pk"), router__isnull=False), user)
    return Subquery(subs.order_by(order).values("router__name")[:1])


class FirstRouterFilter(admin.SimpleListFilter):
    """New customers per site: where each customer first bought."""
    title = "first router"
    parameter_name = "first_router"

    def lookups(self, request, model_admin):
        names = scope(Router.objects.all(), request.user, "pk", "pk").values_list("name", flat=True)
        return [(n, n) for n in names.order_by("name")]

    def queryset(self, request, queryset):
        return queryset.filter(first_router_name=self.value()) if self.value() else queryset


@admin.register(Customer)
class CustomerAdmin(RouterScopedAdmin, ModelAdmin):
    router_lookup = "subscriptions__router"
    list_display = ("phone", "name", "first_router", "last_router", "created_at", "current_plan")
    list_filter = (FirstRouterFilter,)
    readonly_fields = ("first_router", "last_router")
    search_fields = ("phone", "name")
    inlines = [SubscriptionInline, AdViewInline]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            first_router_name=_router_of("created_at", request.user),
            last_router_name=_router_of("-created_at", request.user))

    @admin.display(description="First router", ordering="first_router_name")
    def first_router(self, obj):
        return getattr(obj, "first_router_name", None) or "-"

    @admin.display(description="Last router", ordering="last_router_name")
    def last_router(self, obj):
        return getattr(obj, "last_router_name", None) or "-"

    def get_list_display(self, request):
        if sees_everything(request.user):
            return super().get_list_display(request)

        @admin.display(description="Active plan")
        def plan_here(obj):  # only a package from their own routers
            return self.current_plan(obj, scope(obj.subscriptions.all(), request.user))
        return ("phone", "name", "first_router", "last_router", "created_at", plan_here)

    @admin.display(description="Active plan")
    def current_plan(self, obj, subscriptions=None):
        sub = obj.active_subscription(subscriptions)
        return f"{sub.plan.name} until {timezone.localtime(sub.expires_at):%d %b %H:%M}" if sub else "-"


class WelcomeBonusFilter(admin.SimpleListFilter):
    title = "welcome bonus"
    parameter_name = "bonus"

    def lookups(self, request, model_admin):
        return [("yes", "Got the welcome bonus"), ("no", "No bonus")]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(bonus_minutes__gt=0)
        if self.value() == "no":
            return queryset.filter(bonus_minutes=0)
        return queryset


@admin.register(Subscription)
class SubscriptionAdmin(RouterScopedAdmin, ModelAdmin):
    list_display = ("customer", "plan", "router", "paid", "speed", "data_cap", "starts_at", "expires_at",
                    "bonus_minutes", "ad_minutes", "status")
    readonly_fields = ("paid", "speed", "data_cap", "ad_minutes")
    list_filter = ("status", "plan", "router", WelcomeBonusFilter)
    search_fields = ("customer__phone", "mac_address")
    date_hierarchy = "starts_at"
    raw_id_fields = ("customer", "payment")
    actions = ["cancel_and_disconnect"]

    def get_queryset(self, request):
        return (super().get_queryset(request).select_related("customer", "plan", "router", "payment")
                .annotate(ad_minutes_total=Sum("ad_views__minutes_added",
                                               filter=Q(ad_views__status="completed"))))

    @admin.display(description="Ad minutes", ordering="ad_minutes_total")
    def ad_minutes(self, obj):
        """Minutes added to this package by watching ads."""
        total = getattr(obj, "ad_minutes_total", None)
        return f"+{total}" if total else "-"

    @admin.display(description="Paid (KES)", ordering="payment__amount")
    def paid(self, obj):
        return _paid(obj)

    @admin.display(description="Speed")
    def speed(self, obj):
        """The speed this purchase got: the router's own if set, else the package's."""
        return obj.applied_rate_limit or "No limit"

    @admin.display(description="Data cap")
    def data_cap(self, obj):
        return data_label(obj.applied_data_limit_mb)

    @admin.action(description="Cancel and disconnect")
    def cancel_and_disconnect(self, request, queryset):
        for sub in queryset.filter(status=Subscription.Status.ACTIVE):
            end_subscription(sub, Subscription.Status.CANCELLED)
        messages.success(request, "Cancelled. Live sessions are being disconnected.")

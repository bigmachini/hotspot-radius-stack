from django.contrib import admin
from django.db.models import Prefetch
from unfold.admin import ModelAdmin, TabularInline

from apps.routers.access import managed_routers, sees_everything

from .models import Plan, PlanRouterPrice


class PlanRouterPriceInline(TabularInline):
    model = PlanRouterPrice
    extra = 0
    fields = ("router", "price_kes", "rate_limit", "data_limit_mb")
    verbose_name_plural = ("Sold at these routers (price, speed, data limit; blank = the package's own). "
                           "A router shows only the packages listed for it here.")

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related("router")
        if not sees_everything(request.user):
            qs = qs.filter(router__in=managed_routers(request.user))
        return qs


@admin.register(Plan)
class PlanAdmin(ModelAdmin):
    list_display = ("name", "default_price", "router_prices_column", "duration_minutes", "data_limit_mb",
                    "rate_limit", "devices", "is_popular", "radius_group", "is_active", "sort_order")
    list_editable = ("devices", "is_popular", "is_active", "sort_order")
    prepopulated_fields = {"slug": ("name",)}
    inlines = [PlanRouterPriceInline]

    def get_queryset(self, request):
        prices = PlanRouterPrice.objects.select_related("router")
        if not sees_everything(request.user):
            prices = prices.filter(router__in=managed_routers(request.user))
        return super().get_queryset(request).prefetch_related(
            Prefetch("router_prices", queryset=prices, to_attr="_router_prices"))

    def get_list_display(self, request):
        """Site managers see the price at their router(s) instead of the default price."""
        if sees_everything(request.user):
            return self.list_display
        routers = list(managed_routers(request.user))

        @admin.display(description="Price at your site (KES)")
        def site_price(plan):
            prices = sorted({plan.price_for(r) for r in routers}) or [plan.price_kes]
            return " / ".join(str(p) for p in prices)

        return tuple(site_price if f == "default_price" else f for f in self.list_display)

    @admin.display(description="Default price (KES)", ordering="price_kes")
    def default_price(self, plan):
        return plan.price_kes

    @admin.display(description="Sold at")
    def router_prices_column(self, plan):
        rows = getattr(plan, "_router_prices", [])
        return "; ".join(f"{rp.router.name}: {rp.summary()}" for rp in rows) or "Not assigned"

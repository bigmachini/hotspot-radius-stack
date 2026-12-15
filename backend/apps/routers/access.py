"""Which routers' data each admin user sees. All the rules for site managers are here.

Superusers see everything. Any other staff user is a site manager: they see only data from
the routers that list them under Managers, and can't add, change or delete anything.
"""
from django.contrib import admin

# Admin actions site managers may run, by name. Empty: view only.
# For example {"kick"} would let them disconnect phones from Online now.
MANAGER_ACTIONS: frozenset[str] = frozenset()

# What the "Site manager" group may view (apps.routers.signals keeps the group up to date).
MANAGER_VIEW_PERMISSIONS = [
    ("customers", "customer"), ("customers", "subscription"),
    ("payments", "payment"), ("payments", "smsmessage"),
    ("plans", "plan"), ("plans", "planrouterprice"), ("routers", "router"),
    ("reports", "salesreport"), ("reports", "onlineuser"),
    ("monitoring", "alert"), ("monitoring", "routercheck"), ("monitoring", "outage"), ("monitoring", "timecredit"),
]
MANAGER_GROUP = "Site manager"


def sees_everything(user) -> bool:
    return user.is_active and user.is_superuser


def managed_routers(user):
    from .models import Router
    return Router.objects.filter(managers=user)


def scope(queryset, user, lookup="router", value="pk"):
    """Only the rows linked to the user's routers. lookup leads from the row to the router,
    value is the router field it matches, e.g. ("nasipaddress", "tunnel_ip") for sessions."""
    if sees_everything(user):
        return queryset
    allowed = managed_routers(user).values(value)
    if "__" in lookup:  # through a relation: avoid duplicate rows
        return queryset.filter(pk__in=queryset.model._base_manager.filter(**{f"{lookup}__in": allowed})
                               .values("pk"))
    return queryset.filter(**{f"{lookup}__in": allowed})


class RouterScopedAdmin:
    """Put first in an admin class's bases. Filters the list, the totals and the detail pages:
    someone else's row by URL is "doesn't exist", as Django does for unknown ids."""
    router_lookup = "router"
    router_value = "pk"
    # Filters whose choices would list other sites (e.g. every router IP): hidden from managers.
    manager_hidden_filters: tuple = ()

    def get_queryset(self, request):
        return scope(super().get_queryset(request), request.user, self.router_lookup, self.router_value)

    def has_add_permission(self, request):
        return sees_everything(request.user) and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return sees_everything(request.user) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return sees_everything(request.user) and super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        if sees_everything(request.user):
            return actions
        return {name: a for name, a in actions.items() if name in MANAGER_ACTIONS}

    def get_list_filter(self, request):
        filters = super().get_list_filter(request)
        if sees_everything(request.user):
            return filters
        # Router choices only from the rows they can see.
        return [(f, admin.RelatedOnlyFieldListFilter) if f == "router" else f
                for f in filters if f not in self.manager_hidden_filters]

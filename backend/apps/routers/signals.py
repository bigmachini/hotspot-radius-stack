from django.db.models.signals import post_migrate
from django.dispatch import receiver

from .access import MANAGER_GROUP, MANAGER_VIEW_PERMISSIONS


@receiver(post_migrate)
def ensure_manager_group(sender, **kwargs):
    """The "Site manager" group, with view permissions only.

    Django creates each app's permissions after that app migrates, so check after every app.
    """
    from django.contrib.auth.models import Group, Permission
    from django.db.models import Q

    group, _ = Group.objects.get_or_create(name=MANAGER_GROUP)
    wanted = Q(pk__in=[])
    for app, model in MANAGER_VIEW_PERMISSIONS:
        wanted |= Q(content_type__app_label=app, codename=f"view_{model}")
    group.permissions.add(*Permission.objects.filter(wanted))

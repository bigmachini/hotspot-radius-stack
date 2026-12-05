from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.radius.models import RadGroupReply
from apps.radius.services import sync_plan_group

from .models import Plan


@receiver(post_save, sender=Plan)
def plan_saved(sender, instance, **kwargs):
    sync_plan_group(instance)


@receiver(post_delete, sender=Plan)
def plan_deleted(sender, instance, **kwargs):
    RadGroupReply.objects.filter(groupname=instance.radius_group).delete()

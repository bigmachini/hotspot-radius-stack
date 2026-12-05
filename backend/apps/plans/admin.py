from django.contrib import admin
from unfold.admin import ModelAdmin

from .models import Plan


@admin.register(Plan)
class PlanAdmin(ModelAdmin):
    list_display = ("name", "price_kes", "duration_minutes", "data_limit_mb", "rate_limit",
                    "radius_group", "is_active", "sort_order")
    list_editable = ("is_active", "sort_order")
    prepopulated_fields = {"slug": ("name",)}

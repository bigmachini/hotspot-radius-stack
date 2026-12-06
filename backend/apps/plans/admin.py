from django.contrib import admin
from unfold.admin import ModelAdmin

from .models import Plan


@admin.register(Plan)
class PlanAdmin(ModelAdmin):
    list_display = ("name", "price_kes", "duration_minutes", "data_limit_mb", "rate_limit",
                    "devices", "is_popular", "radius_group", "is_active", "sort_order")
    list_editable = ("devices", "is_popular", "is_active", "sort_order")
    prepopulated_fields = {"slug": ("name",)}

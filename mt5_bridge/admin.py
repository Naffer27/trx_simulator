from django.contrib import admin

from .models import Mt5Account


@admin.register(Mt5Account)
class Mt5AccountAdmin(admin.ModelAdmin):
    list_display = ("login", "user", "is_demo", "group", "leverage", "status",
                    "last_balance", "last_equity", "last_synced_at")
    list_filter = ("is_demo", "status")
    search_fields = ("login", "user__username", "user__email")
    readonly_fields = ("user", "login", "server", "group", "leverage", "is_demo",
                       "request_id", "last_balance", "last_equity", "last_synced_at",
                       "created_at", "updated_at")

    def has_add_permission(self, request):
        return False  # las cuentas se abren desde el flujo, no a mano

    def has_delete_permission(self, request, obj=None):
        return False

    def has_module_permission(self, request):
        from .factory import enabled
        return enabled() and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        from .factory import enabled
        return enabled() and super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        from .factory import enabled
        return enabled() and super().has_change_permission(request, obj)

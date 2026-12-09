"""Risk Desk for the isolated rehearsal, available only in its URL configuration."""
from django.contrib.admin import AdminSite
from django.template.response import TemplateResponse
from django.urls import path

from simulator.permission_levels import is_owner_root
from .calendar_admin import calendar_view
from .book_admin import settings_view
from .fee_settings import fee_settings
from .profit_admin import profit_sharing
from .models import Pool
from .services import local_only, ops


class RehearsalAdmin(AdminSite):
    site_header = "Money Broker — Risk Desk local"
    site_title = "Risk Desk local"
    site_url = "/"

    def has_permission(self, request):
        return ops(request.user) and is_owner_root(request.user)

    def get_urls(self):
        return [
            path("operaciones/pamm/<int:pool_id>/calendario/", self.admin_view(self.calendar), name="calendar"),
            path("operaciones/pamm/reparto/", self.admin_view(self.profit_sharing), name="profit_sharing"),
            path("operaciones/pamm/<int:pool_id>/libros/", self.books, name="books"),
            path("operaciones/pamm/<int:pool_id>/", self.admin_view(self.strategy), name="strategy"),
        ] + super().get_urls()

    def calendar(self, request, pool_id):
        return calendar_view(request, pool_id, admin_site=self)

    def profit_sharing(self, request):
        return profit_sharing(request, admin_site=self)

    def books(self, request, pool_id):
        return settings_view(request, pool_id, admin_site=self)

    def strategy(self, request, pool_id):
        return fee_settings(request, pool_id, admin_site=self)

    def index(self, request, extra_context=None):
        local_only()
        request.current_app = self.name
        return TemplateResponse(request, "pamm_wallet/admin_index.html", {
            **self.each_context(request), "title": "Operaciones · PAMM", "pools": Pool.objects.order_by("name"),
        })


site = RehearsalAdmin(name="local_risk")

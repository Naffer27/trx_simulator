from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path
from . import book_admin, stopout_view, terminal, views
from . import admissions, fund_catalog, staff_integration
from .local_admin import site
from .portal import portal
from .fee_settings import fee_settings
from .ib_settings_view import ib_settings

from . import account_detail, offers

urlpatterns = [
    path("pamm/fondos/<int:pk>/detalle/", account_detail.owner),
    path("integracion/detalle-fondo/", account_detail.audit),
    path("pamm/ofertas/<uuid:ref>/terminal/",offers.terminal),
    path("pamm/ofertas/", offers.owner),
    path("pamm/ofertas/<uuid:ref>/", offers.owner),
    path("pamm/oferta-invitada/<uuid:key>/", offers.invitation),
    path("integracion/ofertas/", offers.review),
    path("integracion/alta-fondos/", fund_catalog.signup),
    path("pamm/fondos/", fund_catalog.catalog, name="fund_catalog"),
    path("pamm/fondos/<int:pool_id>/clientes/", admissions.manager, name="fund_manager_clients"),
    path("integracion/admisiones/", admissions.audit),
    path("pamm/fondos/crear/", fund_catalog.create, name="fund_create"),
    path("pamm/fondos/<int:pool_id>/invertir/", fund_catalog.join, name="fund_join"),
    path('integracion/contratos/', staff_integration.contracts),
    path('integracion/cierres/', staff_integration.distributions),
    path("staff/ops/pamm/<int:pool_id>/stop-out/", stopout_view.settings_view, name="stopout_settings"),
    path("staff/ops/pamm/<int:pool_id>/libro-ejecucion/", book_admin.settings_view, name="book_settings"),
    path("admin-local/", site.urls),
    path("dashboard/v2/", terminal.charts, name="terminal"),
    path("dashboard/v2/chart-library/", terminal.library, name="terminal_library"),
    path("dashboard/v2/pamm/<int:pool_id>/", terminal.data, name="terminal_data"),
    path("pamm/inversion/<int:pool_id>/aportar/", views.dashboard, {"page": "aporte"}, name="aporte"),
    path("staff/ops/pamm/<int:pool_id>/libro/<int:number>/", views.signed_close_review, name="signed_close_review"),
    path("staff/ops/pamm/<int:pool_id>/libro/", views.fee_ledger, name="pamm_fee_ledger"),
    path("staff/ops/pamm/<int:pool_id>/tarifas/", fee_settings, name="fee_settings"),
    path("staff/ops/pamm/<int:pool_id>/comisiones-ib/", ib_settings, name="ib_settings"),
    path("ingresar/", LoginView.as_view(template_name="pamm_wallet/login.html"), name="login"),
    path("salir/", LogoutView.as_view(), name="logout"),
    path("", portal, name="home"),
    path("home/", portal, name="portal_home"),
    path("deposit/", portal, {"page": "deposit"}, name="deposit"),
    path("withdraw/", portal, {"page": "withdraw"}, name="withdraw"),
    path("staff/ops/pamm/fondos/", portal, {"page": "pamm_funds"}, name="pamm_funds"),
    path("staff/ops/", portal, {"page": "payments_ops"}, name="payments_ops"),
]

# Older bookmarks open the first permitted fund. Links within a selected fund retain its id.
for route, page in (("pamm/", "explorar"), ("pamm/inversion/", "inversion"),
                    ("pamm/master/", "master"), ("staff/ops/pamm/", "ops")):
    urlpatterns += [
        path(route, views.dashboard, {"page": page}, name=page),
        path(route + "<int:pool_id>/", views.dashboard, {"page": page}, name=page),
    ]
urlpatterns += [
    path("staff/ops/pamm/proveedor/", views.venue_rehearsal, name="venue_rehearsal"),
    path("staff/ops/pamm/proveedor/<int:pool_id>/", views.venue_rehearsal, name="venue_rehearsal"),
]

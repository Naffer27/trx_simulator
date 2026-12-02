from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path
from . import views
from .portal import portal

urlpatterns = [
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

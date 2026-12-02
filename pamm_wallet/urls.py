from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path
from . import views

urlpatterns = [
    path("ingresar/", LoginView.as_view(template_name="pamm_wallet/login.html"), name="login"),
    path("salir/", LogoutView.as_view(), name="logout"),
    path("", views.dashboard, name="explorar"),
    path("pamm/inversion/", views.dashboard, {"page": "inversion"}, name="inversion"),
    path("pamm/master/", views.dashboard, {"page": "master"}, name="master"),
    path("staff/ops/pamm/", views.dashboard, {"page": "ops"}, name="ops"),
    path("staff/ops/pamm/proveedor/", views.venue_rehearsal, name="venue_rehearsal"),
]

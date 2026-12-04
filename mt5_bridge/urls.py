from django.urls import path

from . import views

app_name = "mt5"

urlpatterns = [
    path("", views.accounts_view, name="accounts"),
    path("abrir/", views.open_view, name="open"),
    path("actualizar/", views.sync_view, name="sync"),
    path("<int:pk>/contrasena/", views.reset_password_view, name="reset_password"),
]

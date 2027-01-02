from django.urls import path

from . import views

urlpatterns = [
    path("home/copy/", views.home, name="copy_home"),
    path("home/copy/<int:pk>/", views.home, name="copy_profile"),
    path("staff/ops/copy/", views.watch, name="copy_ops"),
    path("staff/metrics/copy/", views.watch, {"metrics_only": True}, name="copy_metrics"),
]

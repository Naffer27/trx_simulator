# trx_simulator/urls.py
from django.contrib import admin
from django.urls import path, include
from django.views.generic import RedirectView
from django.conf import settings
from django.conf.urls.static import static

urlpatterns = [
    # Presentation preference only; no locale-prefixed business routes.
    path('i18n/', include('django.conf.urls.i18n')),
    # Admin — path controlled by ADMIN_URL env var (default: admin/)
    path(settings.ADMIN_URL, admin.site.urls),

    # Puente MT5 (404 mientras MT5_ENABLED=false)
    path('mt5/', include(('mt5_bridge.urls', 'mt5'), namespace='mt5')),

    # Monta TODAS las rutas del app en la raíz "/" con namespace "simulator"
    path('', include(('simulator.urls', 'simulator'), namespace='simulator')),

    # Alias opcional: si alguien entra por /simulator/ lo mandamos a la raíz
    path('simulator/', RedirectView.as_view(url='/', permanent=False)),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
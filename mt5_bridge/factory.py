"""Punto unico para obtener el adaptador MT5.

Ajustes (settings de Django o variables de entorno):
- MT5_ENABLED  (default False): interruptor general. Apagado = nada de MT5.
- MT5_ADAPTER  (default "simulated"): "simulated" hoy; "real" cuando exista.
"""
from __future__ import annotations

import os
import threading
from typing import Optional

from .contracts import Mt5Adapter, Mt5NotConfigured
from .simulated import SimulatedMt5

_lock = threading.Lock()
_instance: Optional[Mt5Adapter] = None


def _setting(name: str, default: str) -> str:
    try:
        from django.conf import settings
        value = getattr(settings, name, None)
        if value is not None:
            return str(value)
    except Exception:  # sin Django configurado (tests sueltos)
        pass
    return os.environ.get(name, default)


def enabled() -> bool:
    return _setting("MT5_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}


def get_adapter() -> Mt5Adapter:
    global _instance
    with _lock:
        if _instance is None:
            kind = _setting("MT5_ADAPTER", "simulated").strip().lower()
            if kind == "simulated":
                _instance = SimulatedMt5()
            else:
                raise Mt5NotConfigured(
                    f"adaptador MT5 '{kind}' no esta disponible todavia")
        return _instance


def reset_adapter() -> None:
    """Solo para tests: descarta el adaptador y su estado."""
    global _instance
    with _lock:
        _instance = None

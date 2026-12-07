"""Run an explicitly selected EUR/USD rehearsal against OANDA Practice."""
import argparse
import getpass
import os
from pathlib import Path
import warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--portal", required=True, type=Path, help="Directorio privado del portal PAMM de pruebas")
    parser.add_argument("--pool", required=True, type=int)
    parser.add_argument("--period", required=True, type=int)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ["DJANGO_SETTINGS_MODULE"] = "pamm_wallet.settings"
    from django.conf import settings
    from .. import persistent
    directory = args.portal.resolve()
    profile = persistent.load_profile(directory, create=False)
    persistent.configure(directory, profile)
    import django
    django.setup()
    from ..models import Pool
    from ..services import local_only
    from . import ADAPTER
    from .client import API
    from .roundtrip import run
    local_only()
    pool = Pool.objects.select_related("master__user").get(pk=args.pool)
    if settings.PAMM_CERTIFICATION_ADAPTERS.get(pool.execution_account) != ADAPTER:
        parser.error("La cuenta debe estar asignada al conector de OANDA Practice.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    token = getpass.getpass("Token de OANDA Practice (entrada oculta): ").strip()
    if not token:
        parser.error("Falta el token de la demo.")
    cut = run(pool, pool.master.user, args.period, API(pool.execution_account, token))
    print(f"Período {args.period} · EUR/USD · resultado USD {cut['resultado']} · extracto disponible en Ops.")


if __name__ == "__main__":
    main()

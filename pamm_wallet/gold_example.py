"""Run an independent, persistent, local gold example with four simulated deposits."""
import argparse
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import secrets
from uuid import uuid4

from django.utils import timezone
from . import persistent

ACCOUNT = "ensayo-oro-atlas-4"
ADAPTER = "pamm_wallet.gold_replay.GoldVenue"
DEPOSITS = {"inversor-a": 8000, "inversor-b": 5000, "inversor-c": 3000, "inversor-d": 10000}


def statements(order_id):
    now = timezone.now()
    rows = [
        # cutoff, account cash, gold oz, entry, mark, floating, equity, margin and free cash
        (1, "0", "0", "0", "2000", "0", "0", "0", "0"),
        (2, "26000", "6", "2000", "2200", "1200", "27200", "1200", "24800"),
        (3, "21815.38", "6", "2000", "1950", "-300", "21515.38", "1200", "20315.38"),
    ]
    cuts = {}
    for n, cash, qty, entry, mark, floating, equity, margin, free in rows:
        cuts[str(n)] = dict(reference=f"oro-USD-{n}", as_of=(now - timedelta(days=3-n)).isoformat(),
                            cash=cash, ounces=qty, entry=entry, mark=mark, floating=floating,
                            equity=equity, margin=margin, free=free, currency="USD", symbol="XAUUSD", quantity_unit="troy_ounce", flat=qty == "0", complete=True, orders=[])
    cuts["2"]["orders"].append(dict(id=order_id.hex, venue_id="prueba-compra-oro", symbol="XAUUSD", side="buy",
                                     quantity="6", filled="6", price="2000", status="filled", realized="0", cost="0"))
    return {"account": ACCOUNT, "periods": cuts}


def seed(directory, passwords):
    from django.contrib.auth import get_user_model
    from django.db import transaction
    from simulator.models import OpsAdminProfile, OwnerRoot
    from simulator.wallet_ledger import get_or_create_wallet
    from . import certification, master_orders, payments, services
    from .models import Pool

    services.local_only()
    with transaction.atomic():
        if Pool.objects.exists() or get_user_model().objects.exists():
            raise ValueError("El ejemplo requiere una base nueva y exclusiva de oro.")
        users = {name: get_user_model().objects.create_user(name, password=password, is_staff=name in ("operador", "revisor"))
                 for name, password in passwords.items()}
        OwnerRoot.objects.create(user=users["revisor"], established_by="Ensayo local de oro")
        OpsAdminProfile.objects.create(user=users["operador"], assigned_by=users["revisor"])
        wallets = {name: get_or_create_wallet(user)[0] for name, user in users.items()}
        pool = Pool.objects.create(name="Atlas FX · Oro", strategy_key="atlas", execution_account=ACCOUNT, master=wallets["master"])
        pool.members.add(*(wallets[name] for name in DEPOSITS))
        order_id = uuid4()
        (directory / "extractos-oro.json").write_text(json.dumps(statements(order_id)), encoding="utf-8")

        def close(number):
            cutoff = certification.read_cutoff(pool, number)
            valuation = replace(cutoff.valuation, reference=f"{cutoff.valuation.reference}:r1")
            services.prepare_valuation(pool.pk, users["operador"], number, valuation, certified=cutoff)
            services.approve(pool.pk, users["revisor"], number)
            pool.refresh_from_db()

        for name, cash in DEPOSITS.items():
            payments.submit(users[name], "deposit", cash, uuid4())
            services.request_movement(pool.pk, users[name], 1, "aporte", cash, uuid4())
        close(1)
        master_orders.instruct(pool, users["master"], 2, order_id, "XAUUSD", "buy", 6)
        services.request_movement(pool.pk, users["inversor-a"], 2, "rescate", 50, uuid4())
        close(2)
        close(3)
        if pool.equity != Decimal("21515.38"):
            raise ValueError("El saldo del ejemplo difiere del resultado esperado.")


def open_panel(profile, role, port):
    import subprocess
    import webbrowser
    destination = "staff/ops/pamm/fondos/" if role in ("operador", "revisor") else "pamm/inversion/"
    subprocess.run(["/usr/bin/pbcopy"], input=profile["passwords"][role].encode(), check=True)
    print(f"Usuario: {role}. Pega la contraseña de prueba con ⌘V.", flush=True)
    webbrowser.open(f"http://127.0.0.1:{port}/{destination}")


def main():
    import django
    from django.conf import settings
    from django.core.management import call_command

    parser = argparse.ArgumentParser(description="Historial local de dos valoraciones de oro abierto.")
    parser.add_argument("--open", choices=[*DEPOSITS, "master", "operador", "revisor"])
    parser.add_argument("--prepare", action="store_true")
    args = parser.parse_args()
    os.environ["DJANGO_SETTINGS_MODULE"] = "pamm_wallet.settings"
    os.umask(0o077)
    directory = Path.home() / "Library/Application Support/Money Broker/PAMM pruebas/ensayo-oro"
    port = 8776
    with persistent.stage_lock(directory) as owner:
        target = directory / persistent.PROFILE
        if not target.exists():
            if not owner or any(directory.iterdir()):
                raise SystemExit("Falta el perfil propio del ensayo de oro.")
            profile = {"secret": secrets.token_urlsafe(48), "passwords": {
                role: secrets.token_hex(12) for role in [*DEPOSITS, "master", "operador", "revisor"]}}
            persistent.save_profile(directory, profile)
        if target.is_symlink() or (directory / persistent.DATABASE).is_symlink():
            raise SystemExit("Se requieren archivos locales del ensayo.")
        profile = json.loads(target.read_text())
        if not owner:
            if args.open:
                open_panel(profile, args.open, port)
            return
        persistent.configure(directory, profile)
        settings.PAMM_CERTIFICATION_ADAPTERS = {ACCOUNT: ADAPTER}
        settings.SESSION_COOKIE_NAME = "pamm_oro_session"
        settings.CSRF_COOKIE_NAME = "pamm_oro_csrf"
        django.setup()
        from .models import Pool
        if profile.get("initialized") and not (directory / persistent.DATABASE).is_file():
            raise SystemExit("Falta la base guardada del ensayo de oro.")
        call_command("migrate", interactive=False, verbosity=0)
        if not Pool.objects.filter(execution_account=ACCOUNT).exists():
            if profile.get("initialized"):
                raise SystemExit("Falta el fondo guardado del ensayo de oro.")
            seed(directory, profile["passwords"])
        if not profile.get("initialized"):
            profile["initialized"] = True
            persistent.save_profile(directory, profile)
        pool = Pool.objects.get(execution_account=ACCOUNT)
        print(f"{pool.name} · {pool.periods.filter(approved_at__isnull=False).count()} cierres firmados. Fondo {pool.equity} USD.", flush=True)
        if args.prepare:
            return
        from wsgiref.simple_server import make_server
        from django.contrib.staticfiles.handlers import StaticFilesHandler
        from django.core.wsgi import get_wsgi_application
        with make_server("127.0.0.1", port, StaticFilesHandler(get_wsgi_application())) as server:
            print(f"Historial local en http://127.0.0.1:{port}/staff/ops/pamm/{pool.pk}/", flush=True)
            if args.open:
                open_panel(profile, args.open, port)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()

"""Open the private local Atlas FX profit-sharing exercise, preserving subsequent edits."""
import argparse
from decimal import Decimal
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from urllib.parse import urlencode
from uuid import uuid4
import webbrowser

REPO = Path(__file__).resolve().parents[1]
# Usage: set PAMM_TRIAL_STATE_ROOT to a private rehearsal directory outside the repository.
ROOT = Path(os.environ["PAMM_TRIAL_STATE_ROOT"]).expanduser().resolve()
if ROOT == REPO or REPO in ROOT.parents:
    raise SystemExit("La carpeta de datos del ensayo debe estar fuera del repositorio.")
if not __debug__:
    raise SystemExit("Ejecuta el ensayo con las comprobaciones de Python habilitadas.")
CALENDAR = "--calendario" in sys.argv
STATE = ROOT / ("estado-calendario" if CALENDAR else "estado-reparto")
PORT = 18978 if CALENDAR else 18977
MARKER = "atlas-calendario-semanal" if CALENDAR else "reparto-participacion-individual"
SHARED_ACCOUNT = "atlas-local-compartida"
URL = f"http://127.0.0.1:{PORT}"
ROLES = ("titular", "operador", "revisor", "Ana", "Luis", "inversor-a", "inversor-b")
os.umask(0o077)
sys.path.insert(0, str(REPO))
os.environ["DJANGO_SETTINGS_MODULE"] = "pamm_wallet.settings"

from pamm_wallet import persistent


class Inputs(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {}
        self.feed(html.decode())

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "input" and "name" in fields:
            self.fields[fields["name"]] = fields.get("value", "")


def setup():
    import django
    from django.conf import settings
    with persistent.stage_lock(STATE) as acquired:
        if not acquired:
            raise RuntimeError("Se está preparando la demo. Vuelve a abrirla en unos segundos.")
        file = STATE / "accesos-locales.json"
        if not file.exists():
            if (STATE / persistent.DATABASE).exists():
                raise RuntimeError("Falta el perfil original de esta copia.")
            from tempfile import NamedTemporaryFile
            with NamedTemporaryFile(dir=STATE, mode="w", delete=False) as tmp:
                json.dump({"secret": secrets.token_urlsafe(40),
                           "passwords": {name: secrets.token_urlsafe(16) for name in ROLES}}, tmp)
            os.replace(tmp.name, file)
        info = json.loads(file.read_text())
        persistent.configure(STATE, info)
        settings.SESSION_COOKIE_NAME = "pamm_calendario_local" if CALENDAR else "pamm_reparto_local"
        settings.CSRF_COOKIE_NAME = "pamm_calendario_csrf" if CALENDAR else "pamm_reparto_csrf"
        django.setup()
        from django.core.management import call_command
        from django.db import transaction
        from pamm_wallet.models import Pool
        from pamm_wallet.services import local_only
        local_only()
        call_command("migrate", interactive=False, verbosity=0)
        with transaction.atomic():
            if CALENDAR:
                if not Pool.objects.exists():
                    seed_calendar(info["passwords"])
            elif not Pool.objects.exists():
                seed_demo(info["passwords"])
            if not Pool.objects.filter(execution_account=SHARED_ACCOUNT).exists():
                seed_shared_fund()
    return info["passwords"]


def seed_users(passwords):
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from django.test import Client
    from simulator.models import OpsAdminProfile, OwnerRoot
    from simulator.wallet_ledger import get_or_create_wallet

    sessions = {}
    wallets = {}
    users = {}
    for name in ROLES:
        user = get_user_model().objects.create_user(name, password=passwords[name], is_staff=name in ROLES[:3])
        users[name] = user
        wallets[name], _ = get_or_create_wallet(user)
        sessions[name] = Client(HTTP_HOST="127.0.0.1", enforce_csrf_checks=True)
        if not sessions[name].login(username=name, password=passwords[name]):
            raise RuntimeError("Error de autenticación en la demo.")
    OwnerRoot.objects.create(user=users["titular"], established_by="Ensayo local de reparto")
    OpsAdminProfile.objects.create(user=users["operador"], assigned_by=users["titular"])
    users["revisor"].user_permissions.add(Permission.objects.get(content_type__app_label="pamm_wallet", codename="review_pamm_close"))

    return sessions, wallets


def seed_demo(passwords):
    from django.urls import reverse
    from pamm_wallet.models import Pool
    from simulator.models import BrokerLedger, WalletTransaction
    from simulator.wallet_ledger import reconcile_wallet

    sessions, wallets = seed_users(passwords)

    def page(role, url):
        response = sessions[role].get(url)
        assert response.status_code == 200, (role, url, response.status_code)
        return Inputs(response.content).fields

    def post(role, url, data):
        fields = page(role, url)
        response = sessions[role].post(url, {**data, "csrfmiddlewaretoken": fields["csrfmiddlewaretoken"]})
        assert response.status_code == 302, (role, url, response.status_code)

    for num, trader, who, rate, share, net, trader_usd, broker_usd in (
            (1, "Ana", "inversor-a", 30, 60, 10700, 180, 120),
            (2, "Luis", "inversor-b", 25, 40, 10750, 100, 150)):
        f = Pool.objects.create(name=f"Atlas FX · Cuenta {num}", strategy_key="atlas", master=wallets[trader],
                                execution_account=f"atlas-local-{num}")
        f.members.add(wallets[who])
        config = reverse("local_risk:profit_sharing") + "?" + urlencode(
            {"trader": f.master_id, "cuenta": f.pk, "cliente": wallets[who].pk})
        post("titular", config, {"action": "cliente", "client-previous": 0, "client-percent": rate})
        post("titular", config, {"action": "contrato", "contract-previous": 0, "contract-percent": share,
                                 "contract-reference": f"Ensayo {num} · {trader}", "contract-from_period": 1})
        post(who, reverse("deposit"), {"amount": 10000, "key": str(uuid4())})
        url = reverse("aporte", args=[f.pk])
        form = page(who, url)
        post(who, url, {"action": "request", "period": 1, "fee_version": form["fee_version"],
                        "client_fee": form["client_fee"], "value": 10000, "key": form["key"]})
        ops = reverse("ops", args=[f.pk])
        for n, gross in ((1, 0), (2, 11000)):
            post("operador", ops, {"action": "prepare", "period": n, "gross": gross, "free_cash": gross})
            data = {"action": "approve", "period": n, "revision": 1}
            post("revisor", ops, data)
            totals = (WalletTransaction.objects.count(), BrokerLedger.objects.count())
            post("revisor", ops, data)
            assert (WalletTransaction.objects.count(), BrokerLedger.objects.count()) == totals
        p = f.periods.get(number=2)
        assert Decimal(p.statement["investors"][str(wallets[who].pk)]["value"]) == net
        assert p.fee_entry.wallet_id == f.master_id and p.fee_entry.amount == trader_usd
        assert p.broker_fee_entry.amount == broker_usd and reconcile_wallet(f.master_id)["ok"]
        print(f"{who} · capital {net} USD · {trader} {trader_usd} USD · Money Broker {broker_usd} USD", flush=True)


def seed_shared_fund():
    from django.contrib.auth import get_user_model
    from pamm_wallet import payments, services
    from pamm_wallet.models import ClientFeeRule, Pool

    users = get_user_model().objects
    pool = Pool.objects.create(name="Atlas FX · Fondo compartido", strategy_key="atlas",
                               execution_account=SHARED_ACCOUNT, master=users.get(username="Ana").wallet)
    for name, amount in (("inversor-a", 1000), ("inversor-b", 3000)):
        investor = users.get(username=name)
        pool.members.add(investor.wallet)
        public, personal = ClientFeeRule.effective_terms(pool, investor.wallet.pk)
        payments.submit(investor, "deposit", amount, uuid4())
        services.request_movement(pool.pk, investor, 1, "aporte", amount, uuid4(),
                                  accepted_version=public.pk if public else 0,
                                  accepted_client_fee=personal.pk if personal else 0)
    services.prepare(pool.pk, users.get(username="operador"), 1, 0, 0)
    services.approve(pool.pk, users.get(username="revisor"), 1)


def seed_calendar(passwords):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from django.contrib.auth import get_user_model
    from django.urls import reverse
    from pamm_wallet.models import Pool
    from simulator.wallet_ledger import reconcile_wallet

    def clock(moment):
        return patch("django.utils.timezone.now", return_value=moment)

    friday = datetime(2026, 11, 27, 22, tzinfo=timezone.utc)
    with clock(friday - timedelta(days=3)):
        sessions, _ = seed_users(passwords)
        seed_shared_fund()
        pool = Pool.objects.get(execution_account=SHARED_ACCOUNT)
        admin = reverse("local_risk:calendar", args=[pool.pk])
        mine = reverse("inversion", args=[pool.pk])
        ops = reverse("ops", args=[pool.pk])

        def post(role, url, data):
            session = sessions[role]
            page = session.get(url)
            assert page.status_code == 200
            token = Inputs(page.content).fields["csrfmiddlewaretoken"]
            response = session.post(url, {**data, "csrfmiddlewaretoken": token})
            assert response.status_code == 302 and "/ingresar/" not in response.url and "/login/" not in response.url

        post("titular", admin, {"weekday": 4, "local_time": "17:00", "zone_name": "America/New_York", "previous": 0})
    half = {"action": "request", "kind": "rescate", "period": 2, "value": 50}
    prepare = {"action": "prepare", "period": 2, "gross": 4000, "free_cash": 4000}
    sign = {"action": "approve", "period": 2}
    with clock(friday - timedelta(seconds=1)):
        post("inversor-a", mine, {**half, "key": str(uuid4())})
    with clock(friday):
        post("operador", ops, prepare)
    with clock(friday + timedelta(seconds=1)):
        post("inversor-b", mine, {**half, "key": str(uuid4())})
        post("revisor", ops, sign)
        post("revisor", ops, sign)
        a, b = [get_user_model().objects.get(username="inversor-" + suffix).wallet for suffix in ("a", "b")]
        assert [reconcile_wallet(w.pk)["stored"] for w in (a, b)] == [500, 0]
    with clock(friday + timedelta(weeks=1)):
        post("operador", ops, {**prepare, "period": 3, "gross": 3500, "free_cash": 3500})
        for attempt in range(2):
            post("revisor", ops, {**sign, "period": 3})
        for wallet, period, amount in ((a, 2, 500), (b, 3, 1500)):
            request = pool.movements.get(wallet=wallet, kind="rescate")
            assert request.period == period and request.settled and request.entry.amount == amount
            assert wallet.transactions.filter(note=request.entry.note).count() == 1
            assert reconcile_wallet(wallet.pk)["stored"] == amount
        print("Calendario verificado. Período 2: USD 500,00. Período 3: USD 1.500,00.", flush=True)


def active_demo():
    from urllib.request import ProxyHandler, build_opener
    try:
        with build_opener(ProxyHandler({})).open(URL + "/ingresar/", timeout=1) as response:
            return response.headers.get("X-PAMM-Local") == MARKER
    except OSError:
        return False


def serve():
    from django.contrib.staticfiles.handlers import StaticFilesHandler
    from django.core.wsgi import get_wsgi_application
    from wsgiref.simple_server import make_server
    app = StaticFilesHandler(get_wsgi_application())

    def local_app(environ, start_response):
        def headers(status, values, exc_info=None):
            return start_response(status, [*values, ("X-PAMM-Local", MARKER)], exc_info)
        return app(environ, headers)

    with make_server("127.0.0.1", PORT, local_app) as server:
        server.serve_forever()


def open_portal(passwords, *, participation=False):
    if not active_demo():
        with (STATE / "portal.log").open("a") as log:
            args = [sys.executable, "-IB", __file__, "--serve"]
            if CALENDAR:
                args.append("--calendario")
            proc = subprocess.Popen(args, cwd=ROOT, stdout=log, stderr=log,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        for _ in range(50):
            if active_demo():
                break
            if proc.poll() is not None:
                raise RuntimeError("No se pudo abrir el puerto local. Consulta " + str(STATE / "portal.log"))
            time.sleep(.1)
        else:
            raise RuntimeError("El portal no respondió a tiempo.")
    choices = ("inversor-a", "inversor-b") if participation else ROLES
    if CALENDAR:
        choices = ("titular", "inversor-a", "inversor-b", "operador", "revisor")
    print("Elige tu vista local")
    for i, role in enumerate(choices, 1):
        print(f"{i}. {role}")
    value = input("Número [1]: ").strip() or "1"
    if value not in map(str, range(1, len(choices) + 1)):
        raise ValueError("Selecciona un número de la lista.")
    user = choices[int(value) - 1]
    routes = {"titular": "/admin-local/operaciones/pamm/reparto/", "operador": "/staff/ops/pamm/fondos/",
              "revisor": "/staff/ops/pamm/fondos/", "Ana": "/pamm/master/1/", "Luis": "/pamm/master/2/",
              "inversor-a": "/pamm/inversion/1/", "inversor-b": "/pamm/inversion/2/"}
    if participation or CALENDAR:
        from django.urls import reverse
        from pamm_wallet.models import Pool
        shared = Pool.objects.get(execution_account=SHARED_ACCOUNT)
        view = "local_risk:calendar" if user == "titular" else "ops" if user in ("operador", "revisor") else "inversion"
        routes[user] = "/ingresar/?" + urlencode({"next": reverse(view, args=[shared.pk])})
    subprocess.run(["pbcopy"], input=passwords[user], text=True, check=True)
    print(f"Usuario: {user}. La contraseña de prueba está copiada. Pégala con ⌘V.")
    print("Si estás en otra cuenta, cierra esa sesión primero.")
    webbrowser.open(URL + routes[user])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calendario", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--serve", action="store_true")
    group.add_argument("--verify", action="store_true")
    group.add_argument("--participacion", action="store_true")
    args = parser.parse_args()
    passwords = setup()
    if args.serve:
        serve()
    elif not args.verify:
        open_portal(passwords, participation=args.participacion)

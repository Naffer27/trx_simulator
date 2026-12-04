from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings

from mt5_bridge import factory, services
from mt5_bridge.contracts import Mt5InvalidRequest, Mt5NotConfigured, Side
from mt5_bridge.models import Mt5Account

User = get_user_model()
PW = "Clave#2026x"


def make_user(name="ana", email="ana@example.com"):
    return User.objects.create_user(username=name, email=email, password="x", first_name="Ana", last_name="Perez")


@override_settings(MT5_ENABLED=True, MT5_ADAPTER="simulated")
class ServiceTests(TestCase):
    def setUp(self):
        factory.reset_adapter()
        self.user = make_user()

    def tearDown(self):
        factory.reset_adapter()

    def test_abrir_cuenta_crea_vinculo_y_cuenta_en_mt5(self):
        acct = services.open_account(user=self.user, group="real\\live", leverage=100,
                                     is_demo=False, password=PW, request_id="open-1")
        self.assertEqual(acct.user, self.user)
        self.assertFalse(acct.is_demo)
        self.assertEqual(acct.last_balance, D("0"))
        self.assertEqual(factory.get_adapter().get_account(acct.login).email, "ana@example.com")

    def test_mismo_request_id_no_duplica_nada(self):
        a = services.open_account(user=self.user, group="g", leverage=100, is_demo=True, password=PW, request_id="r")
        b = services.open_account(user=self.user, group="g", leverage=100, is_demo=True, password=PW, request_id="r")
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(Mt5Account.objects.count(), 1)

    def test_request_id_de_otro_cliente_se_rechaza(self):
        services.open_account(user=self.user, group="g", leverage=100, is_demo=True, password=PW, request_id="r")
        otro = make_user("luis", "luis@example.com")
        with self.assertRaises(Mt5InvalidRequest):
            services.open_account(user=otro, group="g", leverage=100, is_demo=True, password=PW, request_id="r")

    def test_un_cliente_puede_tener_varias_cuentas(self):
        services.open_account(user=self.user, group="g", leverage=100, is_demo=True, password=PW, request_id="a")
        services.open_account(user=self.user, group="g", leverage=200, is_demo=False, password=PW, request_id="b")
        self.assertEqual(self.user.mt5_accounts.count(), 2)
        self.assertEqual(len({x.login for x in self.user.mt5_accounts.all()}), 2)

    def test_sin_correo_no_se_abre_cuenta_y_no_queda_nada_guardado(self):
        sin_correo = make_user("sc", "")
        with self.assertRaises(Exception):
            services.open_account(user=sin_correo, group="g", leverage=100, is_demo=True, password=PW, request_id="x")
        self.assertEqual(Mt5Account.objects.count(), 0)

    def test_sincronizar_copia_saldo_y_equity_de_mt5(self):
        acct = services.open_account(user=self.user, group="g", leverage=100, is_demo=False, password=PW, request_id="s")
        mt5 = factory.get_adapter()
        mt5.balance_operation(login=acct.login, amount=D("2500"), comment="dep")
        r = mt5.place_order(login=acct.login, symbol="EURUSD", side=Side.BUY, volume=D("1"))
        mt5.set_quote("EURUSD", D("1.09500"), D("1.09510"))
        services.sync_account(acct)
        acct.refresh_from_db()
        self.assertEqual(acct.last_balance, D("2500.00"))
        self.assertGreater(acct.last_equity, acct.last_balance)
        self.assertIsNotNone(acct.last_synced_at)
        self.assertTrue(r.ok)

    def test_sync_all_solo_cuentas_activas(self):
        a = services.open_account(user=self.user, group="g", leverage=100, is_demo=True, password=PW, request_id="a")
        services.open_account(user=self.user, group="g", leverage=100, is_demo=True, password=PW, request_id="b")
        Mt5Account.objects.filter(pk=a.pk).update(status=Mt5Account.STATUS_DISABLED)
        self.assertEqual(services.sync_all(), 1)

    def test_login_es_unico_en_la_base(self):
        a = services.open_account(user=self.user, group="g", leverage=100, is_demo=True, password=PW, request_id="a")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Mt5Account.objects.create(user=self.user, login=a.login, group="g", leverage=1, request_id="otro")

    def test_no_se_puede_borrar_un_cliente_con_cuentas_mt5(self):
        services.open_account(user=self.user, group="g", leverage=100, is_demo=True, password=PW, request_id="a")
        from django.db.models import ProtectedError
        with self.assertRaises(ProtectedError):
            self.user.delete()


class ApagadoTests(TestCase):
    def test_con_mt5_apagado_nada_funciona(self):
        factory.reset_adapter()
        user = make_user()
        with override_settings(MT5_ENABLED=False):
            with self.assertRaises(Mt5NotConfigured):
                services.open_account(user=user, group="g", leverage=100, is_demo=True, password=PW, request_id="a")
        self.assertEqual(Mt5Account.objects.count(), 0)


@override_settings(MT5_ENABLED=True, MT5_ADAPTER="simulated")
class PasswordTests(TestCase):
    def setUp(self):
        factory.reset_adapter()
        self.user = make_user()

    def tearDown(self):
        factory.reset_adapter()

    def test_la_cuenta_nace_con_la_contrasena_que_eligio_el_cliente(self):
        acct = services.open_account(user=self.user, group="g", leverage=100, is_demo=True,
                                     password="Mia#Clave99", request_id="p1")
        mt5 = factory.get_adapter()
        self.assertTrue(mt5.verify_password(acct.login, "Mia#Clave99"))
        self.assertFalse(mt5.verify_password(acct.login, "otra"))

    def test_la_contrasena_no_se_guarda_en_la_base(self):
        acct = services.open_account(user=self.user, group="g", leverage=100, is_demo=True,
                                     password="Mia#Clave99", request_id="p2")
        from django.forms.models import model_to_dict
        valores = " ".join(str(v) for v in model_to_dict(Mt5Account.objects.get(pk=acct.pk)).values())
        self.assertNotIn("Mia#Clave99", valores)
        self.assertNotIn("Mia#Clave99", repr(acct))

    def test_contrasena_debil_no_abre_cuenta(self):
        for pw in ["Ab1#xyz", "sinnumeros", "SOLOMAYUS12345", "tiene espacio1A#", "Demasiado#Larga#123456"]:
            with self.assertRaises(Mt5InvalidRequest, msg=pw):
                services.open_account(user=self.user, group="g", leverage=100, is_demo=True,
                                      password=pw, request_id="w-" + pw)
        self.assertEqual(Mt5Account.objects.count(), 0)

    def test_restablecer_cambia_la_contrasena(self):
        acct = services.open_account(user=self.user, group="g", leverage=100, is_demo=True,
                                     password="Mia#Clave99", request_id="p3")
        services.reset_password(acct, "Nueva#Clave77")
        mt5 = factory.get_adapter()
        self.assertTrue(mt5.verify_password(acct.login, "Nueva#Clave77"))
        self.assertFalse(mt5.verify_password(acct.login, "Mia#Clave99"))

    def test_restablecer_con_clave_debil_no_cambia_nada(self):
        acct = services.open_account(user=self.user, group="g", leverage=100, is_demo=True,
                                     password="Mia#Clave99", request_id="p4")
        with self.assertRaises(Mt5InvalidRequest):
            services.reset_password(acct, "123")
        self.assertTrue(factory.get_adapter().verify_password(acct.login, "Mia#Clave99"))

    def test_no_se_restablece_una_cuenta_desactivada(self):
        acct = services.open_account(user=self.user, group="g", leverage=100, is_demo=True,
                                     password="Mia#Clave99", request_id="p5")
        Mt5Account.objects.filter(pk=acct.pk).update(status=Mt5Account.STATUS_DISABLED)
        acct.refresh_from_db()
        with self.assertRaises(Mt5InvalidRequest):
            services.reset_password(acct, "Nueva#Clave77")

from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from mt5_bridge import factory
from mt5_bridge.models import Mt5Account

User = get_user_model()
PW = "Clave#2026x"


def make_user(name="ana", email="ana@example.com"):
    return User.objects.create_user(username=name, email=email, password="x", first_name="Ana", last_name="Perez")


@override_settings(MT5_ENABLED=True, MT5_ADAPTER="simulated")
class ViewTests(TestCase):
    def setUp(self):
        factory.reset_adapter()
        cache.clear()
        self.user = make_user()
        self.client.force_login(self.user)

    def tearDown(self):
        factory.reset_adapter()
        cache.clear()

    def open(self, **over):
        data = {"request_id": "rid-1", "kind": "demo", "leverage": "100", "password": PW, "password2": PW}
        data.update(over)
        return self.client.post(reverse("mt5:open"), data, follow=True)

    def test_pantalla_carga_con_marca_y_formulario(self):
        r = self.client.get(reverse("mt5:accounts"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Mis cuentas")
        self.assertContains(r, "#F5C518")
        self.assertContains(r, "Abrir cuenta MT5")

    def test_sin_sesion_manda_al_login(self):
        self.client.logout()
        r = self.client.get(reverse("mt5:accounts"))
        self.assertEqual(r.status_code, 302)

    @override_settings(MT5_ENABLED=False)
    def test_apagado_es_404_en_todas_las_rutas(self):
        self.assertEqual(self.client.get(reverse("mt5:accounts")).status_code, 404)
        self.assertEqual(self.client.post(reverse("mt5:open"), {}).status_code, 404)
        self.assertEqual(self.client.post(reverse("mt5:sync")).status_code, 404)

    def test_abrir_cuenta_demo_funciona_y_aparece_en_pantalla(self):
        r = self.open()
        self.assertEqual(Mt5Account.objects.filter(user=self.user).count(), 1)
        acct = Mt5Account.objects.get()
        self.assertTrue(acct.is_demo)
        self.assertContains(r, str(acct.login))
        self.assertContains(r, "creada")

    def test_la_contrasena_no_aparece_en_la_respuesta_ni_en_la_base(self):
        r = self.open()
        self.assertNotContains(r, PW)
        from django.forms.models import model_to_dict
        self.assertNotIn(PW, str(model_to_dict(Mt5Account.objects.get())))

    def test_doble_envio_con_el_mismo_request_id_crea_una_sola_cuenta(self):
        self.open()
        self.open()
        self.assertEqual(Mt5Account.objects.count(), 1)

    def test_contrasenas_distintas_no_crean_cuenta(self):
        r = self.open(password2="otra")
        self.assertEqual(Mt5Account.objects.count(), 0)
        self.assertContains(r, "no coinciden")

    def test_contrasena_debil_no_crea_cuenta(self):
        r = self.open(password="abc", password2="abc")
        self.assertEqual(Mt5Account.objects.count(), 0)
        self.assertContains(r, "entre 8 y 16")

    def test_cuenta_real_bloqueada_por_defecto(self):
        r = self.open(kind="real")
        self.assertEqual(Mt5Account.objects.count(), 0)
        self.assertContains(r, "reales")

    @override_settings(MT5_ALLOW_REAL=True)
    def test_cuenta_real_se_abre_si_se_permite(self):
        self.open(kind="real")
        self.assertFalse(Mt5Account.objects.get().is_demo)

    def test_apalancamiento_fuera_de_la_lista_se_rechaza(self):
        self.open(leverage="5000")
        self.assertEqual(Mt5Account.objects.count(), 0)

    @override_settings(MT5_MAX_ACCOUNTS=2)
    def test_maximo_de_cuentas(self):
        self.open(request_id="a")
        self.open(request_id="b")
        r = self.open(request_id="c")
        self.assertEqual(Mt5Account.objects.count(), 2)
        self.assertContains(r, "máximo")

    def test_sin_correo_no_abre(self):
        sc = make_user("sc", "")
        self.client.force_login(sc)
        self.open()
        self.assertEqual(Mt5Account.objects.count(), 0)

    def test_cada_cliente_ve_solo_sus_cuentas(self):
        self.open()
        mia = Mt5Account.objects.get()
        otro = make_user("luis", "luis@example.com")
        self.client.force_login(otro)
        r = self.client.get(reverse("mt5:accounts"))
        self.assertNotContains(r, str(mia.login))

    def test_actualizar_saldos(self):
        self.open()
        acct = Mt5Account.objects.get()
        factory.get_adapter().balance_operation(login=acct.login, amount=500, comment="dep")
        self.client.post(reverse("mt5:sync"))
        acct.refresh_from_db()
        self.assertEqual(int(acct.last_balance), 500)


@override_settings(MT5_ENABLED=True, MT5_ADAPTER="simulated")
class ResetPasswordViewTests(TestCase):
    def setUp(self):
        factory.reset_adapter()
        cache.clear()
        self.user = make_user()
        self.client.force_login(self.user)
        self.client.post(reverse("mt5:open"), {"request_id": "r", "kind": "demo", "leverage": "100",
                                                "password": PW, "password2": PW})
        self.acct = Mt5Account.objects.get()
        self.url = reverse("mt5:reset_password", args=[self.acct.pk])

    def tearDown(self):
        factory.reset_adapter()
        cache.clear()

    def reset(self, code="123456", pw="Nueva#Clave77", pw2=None):
        return self.client.post(self.url, {"code": code, "password": pw, "password2": pw2 or pw}, follow=True)

    @mock.patch("mt5_bridge.views._verify_totp", return_value=True)
    def test_con_authy_correcto_cambia_la_contrasena(self, _):
        r = self.reset()
        self.assertContains(r, "actualizada")
        self.assertTrue(factory.get_adapter().verify_password(self.acct.login, "Nueva#Clave77"))

    @mock.patch("mt5_bridge.views._verify_totp", return_value=False)
    def test_con_authy_incorrecto_no_cambia_nada(self, _):
        r = self.reset()
        self.assertContains(r, "incorrecto")
        self.assertTrue(factory.get_adapter().verify_password(self.acct.login, PW))

    @mock.patch("mt5_bridge.views._verify_totp", return_value=True)
    def test_un_mismo_codigo_no_sirve_dos_veces(self, _):
        self.reset(code="111111")
        r = self.reset(code="111111", pw="Otra#Clave88")
        self.assertContains(r, "incorrecto")
        self.assertTrue(factory.get_adapter().verify_password(self.acct.login, "Nueva#Clave77"))

    @mock.patch("mt5_bridge.views._verify_totp", return_value=False)
    def test_cinco_fallos_bloquean_aunque_el_codigo_sea_bueno(self, m):
        for i in range(5):
            self.reset(code=f"00000{i}")
        m.return_value = True
        r = self.reset(code="999999")
        self.assertContains(r, "Demasiados intentos")
        self.assertTrue(factory.get_adapter().verify_password(self.acct.login, PW))

    @mock.patch("mt5_bridge.views._verify_totp", return_value=True)
    def test_contrasena_debil_o_distinta_se_rechaza(self, _):
        self.reset(pw="abc")
        self.reset(code="222222", pw="Nueva#Clave77", pw2="otra")
        self.assertTrue(factory.get_adapter().verify_password(self.acct.login, PW))

    @mock.patch("mt5_bridge.views._verify_totp", return_value=True)
    def test_no_se_puede_tocar_la_cuenta_de_otro_cliente(self, _):
        otro = make_user("luis", "luis@example.com")
        self.client.force_login(otro)
        r = self.client.post(self.url, {"code": "123456", "password": "Nueva#Clave77", "password2": "Nueva#Clave77"})
        self.assertEqual(r.status_code, 404)
        self.assertTrue(factory.get_adapter().verify_password(self.acct.login, PW))

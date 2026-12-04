import os
import unittest
from decimal import Decimal as D

from mt5_bridge import factory
from mt5_bridge.contracts import (
    RET_INVALID, RET_INVALID_VOLUME, RET_NO_MONEY, RET_NO_POSITION, RET_OK,
    Mt5Adapter, Mt5AccountNotFound, Mt5InvalidRequest, Mt5NotConfigured, Side,
)
from mt5_bridge.simulated import SimulatedMt5


def new_account(mt5, deposit="10000", leverage=100):
    acct = mt5.create_account(name="Ana Perez", email="ana@example.com",
                              group="real\\live", leverage=leverage, is_demo=False,
                              password="Clave#2026x")
    if deposit:
        mt5.balance_operation(login=acct.login, amount=D(deposit), comment="deposito")
    return acct.login


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.mt5 = SimulatedMt5()

    def test_cumple_el_contrato(self):
        self.assertIsInstance(self.mt5, Mt5Adapter)

    def test_crear_cuenta_inicia_en_cero_y_con_login_unico(self):
        a = self.mt5.create_account(name="A", email="a@x.com", group="g", leverage=100, is_demo=True, password="Clave#2026x")
        b = self.mt5.create_account(name="B", email="b@x.com", group="g", leverage=100, is_demo=True, password="Clave#2026x")
        self.assertEqual(a.balance, D("0"))
        self.assertNotEqual(a.login, b.login)
        self.assertTrue(a.is_demo)

    def test_crear_cuenta_con_mismo_request_id_no_duplica(self):
        kw = dict(name="A", email="a@x.com", group="g", leverage=100, is_demo=False, password="Clave#2026x", request_id="r1")
        a = self.mt5.create_account(**kw)
        b = self.mt5.create_account(**kw)
        self.assertEqual(a.login, b.login)

    def test_datos_invalidos_lanzan_error(self):
        with self.assertRaises(Mt5InvalidRequest):
            self.mt5.create_account(name="", email="a@x.com", group="g", leverage=100, is_demo=False, password="Clave#2026x")
        with self.assertRaises(Mt5InvalidRequest):
            self.mt5.create_account(name="A", email="a@x.com", group="g", leverage=0, is_demo=False, password="Clave#2026x")

    def test_cuenta_inexistente_lanza_error(self):
        with self.assertRaises(Mt5AccountNotFound):
            self.mt5.get_account(999)

    def test_deposito_y_retiro(self):
        login = new_account(self.mt5, "1000")
        self.assertEqual(self.mt5.get_account(login).balance, D("1000"))
        r = self.mt5.balance_operation(login=login, amount=D("-400"), comment="retiro")
        self.assertTrue(r.ok)
        self.assertEqual(self.mt5.get_account(login).balance, D("600"))

    def test_retiro_mayor_al_libre_se_rechaza(self):
        login = new_account(self.mt5, "100")
        r = self.mt5.balance_operation(login=login, amount=D("-500"), comment="retiro")
        self.assertFalse(r.ok)
        self.assertEqual(r.retcode, RET_NO_MONEY)
        self.assertEqual(self.mt5.get_account(login).balance, D("100"))

    def test_deposito_repetido_con_mismo_request_id_se_aplica_una_vez(self):
        login = new_account(self.mt5, deposit=None)
        for _ in range(3):
            self.mt5.balance_operation(login=login, amount=D("250"), comment="dep", request_id="dep-1")
        self.assertEqual(self.mt5.get_account(login).balance, D("250"))
        kinds = [d.kind for d in self.mt5.list_deals(login)]
        self.assertEqual(kinds.count("balance"), 1)


class TradingTests(unittest.TestCase):
    def setUp(self):
        self.mt5 = SimulatedMt5()
        self.login = new_account(self.mt5, "10000")

    def test_comprar_abre_posicion_con_margen(self):
        r = self.mt5.place_order(login=self.login, symbol="EURUSD", side=Side.BUY, volume=D("0.10"))
        self.assertTrue(r.ok)
        self.assertEqual(r.retcode, RET_OK)
        acct = self.mt5.get_account(self.login)
        self.assertGreater(acct.margin, D("0"))
        self.assertEqual(len(self.mt5.list_positions(self.login)), 1)

    def test_ganancia_flotante_sube_el_equity_y_el_cierre_sube_el_balance(self):
        r = self.mt5.place_order(login=self.login, symbol="EURUSD", side=Side.BUY, volume=D("1"))
        self.mt5.set_quote("EURUSD", D("1.09500"), D("1.09510"))  # +0.0100 sobre el ask de entrada
        acct = self.mt5.get_account(self.login)
        self.assertGreater(acct.equity, acct.balance)
        c = self.mt5.close_position(login=self.login, ticket=r.position_ticket)
        self.assertTrue(c.ok)
        self.assertEqual(self.mt5.list_positions(self.login), [])
        self.assertGreater(self.mt5.get_account(self.login).balance, D("10000"))

    def test_venta_gana_cuando_el_precio_baja(self):
        r = self.mt5.place_order(login=self.login, symbol="EURUSD", side=Side.SELL, volume=D("1"))
        self.mt5.set_quote("EURUSD", D("1.07000"), D("1.07010"))
        self.mt5.close_position(login=self.login, ticket=r.position_ticket)
        self.assertGreater(self.mt5.get_account(self.login).balance, D("10000"))

    def test_cierre_parcial_deja_el_resto_abierto(self):
        r = self.mt5.place_order(login=self.login, symbol="XAUUSD", side=Side.BUY, volume=D("1.0"))
        c = self.mt5.close_position(login=self.login, ticket=r.position_ticket, volume=D("0.4"))
        self.assertTrue(c.ok)
        pos = self.mt5.list_positions(self.login)
        self.assertEqual(len(pos), 1)
        self.assertEqual(pos[0].volume, D("0.6"))

    def test_sin_margen_se_rechaza(self):
        r = self.mt5.place_order(login=self.login, symbol="EURUSD", side=Side.BUY, volume=D("100"))
        self.assertFalse(r.ok)
        self.assertEqual(r.retcode, RET_NO_MONEY)
        self.assertEqual(self.mt5.list_positions(self.login), [])

    def test_volumen_y_simbolo_invalidos(self):
        self.assertEqual(self.mt5.place_order(login=self.login, symbol="EURUSD", side=Side.BUY,
                                              volume=D("0")).retcode, RET_INVALID_VOLUME)
        self.assertEqual(self.mt5.place_order(login=self.login, symbol="NOEXISTE", side=Side.BUY,
                                              volume=D("1")).retcode, RET_INVALID)

    def test_orden_repetida_con_mismo_request_id_no_duplica(self):
        kw = dict(login=self.login, symbol="EURUSD", side=Side.BUY, volume=D("0.1"), request_id="o-1")
        a = self.mt5.place_order(**kw)
        b = self.mt5.place_order(**kw)
        self.assertEqual(a.position_ticket, b.position_ticket)
        self.assertEqual(len(self.mt5.list_positions(self.login)), 1)

    def test_cerrar_posicion_ajena_o_inexistente(self):
        otro = new_account(self.mt5, "5000")
        r = self.mt5.place_order(login=self.login, symbol="EURUSD", side=Side.BUY, volume=D("0.1"))
        self.assertEqual(self.mt5.close_position(login=otro, ticket=r.position_ticket).retcode, RET_NO_POSITION)
        self.assertEqual(self.mt5.close_position(login=self.login, ticket=99999).retcode, RET_NO_POSITION)

    def test_historial_registra_operaciones_en_orden(self):
        r = self.mt5.place_order(login=self.login, symbol="EURUSD", side=Side.BUY, volume=D("0.1"))
        self.mt5.close_position(login=self.login, ticket=r.position_ticket)
        kinds = [d.kind for d in self.mt5.list_deals(self.login)]
        self.assertEqual(kinds, ["balance", "buy", "sell"])

    def test_el_balance_siempre_cuadra_con_el_historial(self):
        r = self.mt5.place_order(login=self.login, symbol="EURUSD", side=Side.BUY, volume=D("1"))
        self.mt5.set_quote("EURUSD", D("1.09000"), D("1.09010"))
        self.mt5.close_position(login=self.login, ticket=r.position_ticket)
        deals = self.mt5.list_deals(self.login)
        total = sum((d.amount + d.profit for d in deals), D("0"))
        self.assertEqual(self.mt5.get_account(self.login).balance, total)


class FactoryTests(unittest.TestCase):
    def setUp(self):
        factory.reset_adapter()
        self._old = {k: os.environ.get(k) for k in ("MT5_ENABLED", "MT5_ADAPTER")}

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        factory.reset_adapter()

    def test_apagado_por_defecto(self):
        os.environ.pop("MT5_ENABLED", None)
        self.assertFalse(factory.enabled())

    def test_se_enciende_con_la_variable(self):
        os.environ["MT5_ENABLED"] = "true"
        self.assertTrue(factory.enabled())

    def test_por_defecto_entrega_el_simulador_y_es_el_mismo_objeto(self):
        os.environ.pop("MT5_ADAPTER", None)
        self.assertIs(factory.get_adapter(), factory.get_adapter())
        self.assertIsInstance(factory.get_adapter(), SimulatedMt5)

    def test_adaptador_real_aun_no_esta_configurado(self):
        os.environ["MT5_ADAPTER"] = "real"
        with self.assertRaises(Mt5NotConfigured):
            factory.get_adapter()


if __name__ == "__main__":
    unittest.main()

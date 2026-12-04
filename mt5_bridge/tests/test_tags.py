from django.template import Context, Template
from django.test import SimpleTestCase, override_settings

from mt5_bridge import factory

TPL = Template("{% load mt5_tags %}{% mt5_url account as l %}{% if l %}<a href=\"{{ l }}\">MT5</a>{% endif %}")


class Acc:
    pk = 4


class TagTests(SimpleTestCase):
    def render(self, account):
        return TPL.render(Context({"account": account}))

    @override_settings(MT5_ENABLED=True)
    def test_encendido_muestra_el_boton_con_ancla_de_la_cuenta(self):
        out = self.render(Acc())
        self.assertIn('href="/mt5/#mb-4"', out)

    @override_settings(MT5_ENABLED=False)
    def test_apagado_no_muestra_nada(self):
        self.assertEqual(self.render(Acc()).strip(), "")

    @override_settings(MT5_ENABLED=True)
    def test_sin_cuenta_no_muestra_nada(self):
        self.assertEqual(self.render(None).strip(), "")

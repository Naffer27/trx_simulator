"""Exercise only the seeded second period, through the links served by the portal."""
import argparse
from html.parser import HTMLParser
from http.cookiejar import CookieJar
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.html, self.links, self.fields = html, {}, {}
        self.href, self.label = None, []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            self.href, self.label = attrs.get("href"), []
        if tag == "input" and "name" in attrs:
            self.fields.setdefault(attrs["name"], attrs.get("value", ""))

    def handle_data(self, data):
        if self.href:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links[" ".join("".join(self.label).split())] = self.href
            self.href = None


class Browser:
    def __init__(self, origin):
        self.origin = origin
        self.http = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def visit(self, path, form=None):
        assert path.startswith("/") and not path.startswith("//")
        data = urlencode(form).encode() if form is not None else None
        with self.http.open(self.origin + path, data, timeout=15) as r:
            assert r.url.startswith(self.origin + "/")
            return Page(r.read().decode())

    def submit(self, path, **fields):
        token = self.visit(path).fields["csrfmiddlewaretoken"]
        return self.visit(path, {"csrfmiddlewaretoken": token, **fields})

    def login(self, name, password):
        return self.submit("/ingresar/?next=/home/", username=name, password=password)

    def fund_from_home(self, home):
        hub = self.visit(home.links["Ops"])
        assert "Money Ops" in hub.links and "PAMM" in hub.links
        assert hub.html.index(">Money Ops</a>") < hub.html.index(">PAMM</a>")
        return self.visit(hub.links["PAMM"]).links["Atlas FX"]


def is_signed(page):
    return ("<td>2</td><td>1</td><td>operador</td><td>revisor</td>" in page.html
            and "$17.600,00" in page.html and "$300,00" in page.html and "$17.300,00" in page.html)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("credentials", type=Path)
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--read-only", action="store_true")
    args = parser.parse_args()
    origin = f"http://127.0.0.1:{args.port}"
    users = json.loads(args.credentials.read_text())
    maker, reviewer, investor = (Browser(origin) for _ in range(3))
    ops = maker.fund_from_home(maker.login("operador", users["operador"]))
    assert reviewer.fund_from_home(reviewer.login("revisor", users["revisor"])) == ops
    member_home = investor.login("inversor-a", users["inversor-a"])
    assert "Ops" not in member_home.links
    try:
        investor.visit(ops)
    except HTTPError as error:
        assert error.code == 403
    else:
        raise RuntimeError("La cuenta inversora obtuvo acceso a Ops.")
    panel = maker.visit(ops)
    if not is_signed(panel):
        assert not args.read_only, "El cierre de referencia no aparece en el historial."
        assert "Cierre del período 2" in panel.html and "$16.000,00" in panel.html, "El fondo ya tiene otro recorrido."
        provider = panel.links["Probar proveedor ficticio"]
        if "pendiente de segunda firma" not in panel.html:
            quote = maker.submit(provider, action="preview", period=2, revision=1, scenario="normal")
            assert "$17.600,00" in quote.html and "Enviar valoración a segunda firma" in quote.html
            panel = maker.submit(provider, action="prepare", period=2, revision=1, scenario="normal")
        assert all(text in panel.html for text in ("Versión 1 pendiente de segunda firma", "Preparada por operador", "Ejecución completa", "$17.600,00", "$300,00", "$17.300,00")), "El borrador no corresponde al ensayo."
        try:
            maker.submit(ops, action="approve", period=2, revision=1)
        except HTTPError as error:
            assert error.code == 403
        else:
            raise RuntimeError("El operador pudo firmar su propio cierre.")
        assert "Confirmar con segunda firma" in reviewer.visit(ops).html
        assert is_signed(reviewer.submit(ops, action="approve", period=2, revision=1))
    print("VERIFICADO Ops → PAMM → Atlas FX. Período 2: operador y revisor. Bruto 17.600 USD, fondo 17.300 USD, comisión 300 USD. Acceso de inversor a Ops denegado.")


if __name__ == "__main__":
    main()

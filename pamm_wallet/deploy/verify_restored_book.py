"""Replay paid redemptions only in a temporary restoration of a rehearsal backup."""
import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory


def require(condition, message):
    if not condition:
        raise ValueError(message)


def financial_digest(connection):
    tables = connection.execute("""
        SELECT name FROM sqlite_master WHERE type='table' AND
          (name LIKE 'pamm_wallet_%' OR name IN ('simulator_wallet','simulator_wallettransaction',
           'simulator_brokerledger','simulator_deposit','simulator_withdrawalrequest'))
        ORDER BY name
    """).fetchall()
    digest = sha256()
    for (table,) in tables:
        digest.update(table.encode())
        quoted = '"' + table.replace('"', '""') + '"'
        for row in connection.execute('SELECT * FROM ' + quoted + ' ORDER BY rowid'):
            digest.update(repr(row).encode() + b'\n')
    return digest.hexdigest()


class WalletRows(HTMLParser):
    """Read the values actually rendered in the investor's wallet table."""
    def __init__(self):
        super().__init__()
        self.heading = False
        self.wait_table = False
        self.in_table = False
        self.seen = 0
        self.cells = []
        self.cell = None
        self.entries = []

    def handle_starttag(self, tag, attrs):
        if tag == 'h2':
            self.heading = True
        if tag == 'table' and self.wait_table:
            self.in_table = True
            self.wait_table = False
            self.seen += 1
        if self.in_table and tag == 'tr':
            self.cells = []
        if self.in_table and tag == 'td':
            self.cell = []

    def handle_data(self, data):
        if self.heading and data.strip() == 'Movimientos de mi billetera':
            self.wait_table = True
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == 'h2':
            self.heading = False
        if tag == 'td' and self.cell is not None:
            self.cells.append(''.join(self.cell).strip())
            self.cell = None
        if tag == 'tr' and self.in_table and len(self.cells) == 3:
            self.entries.append(tuple(self.cells))
        if tag == 'table':
            self.in_table = False


def verify(snapshot, directory, credentials=None):
    from django.conf import settings
    import django

    from pamm_wallet import persistent
    # Open the source read-only; all Django writes target this private temporary directory.
    target = directory / persistent.DATABASE
    with closing(sqlite3.connect(snapshot.as_uri() + '?mode=ro', uri=True)) as src:
        markers = src.execute("SELECT count(*) FROM pamm_wallet_pool WHERE execution_account='ensayo-atlas-usd'").fetchone()
        require(markers == (1,), 'El respaldo no pertenece al ensayo privado.')
        with closing(sqlite3.connect(target)) as dest:
            src.backup(dest)
            require(dest.execute('PRAGMA integrity_check').fetchall() == [('ok',)] and
                    not dest.execute('PRAGMA foreign_key_check').fetchone(), 'Respaldo inconsistente.')
            require(financial_digest(src) == financial_digest(dest), 'La restauración difiere del respaldo.')
    persistent.configure(directory, {'secret':settings.SECRET_KEY})
    django.setup()
    from django.contrib.auth import get_user_model
    from django.db import connection
    from django.test import Client
    from pamm_wallet import services
    from pamm_wallet.deploy.verify_close import Browser
    from pamm_wallet.models import Pool
    from simulator.templatetags.pamm_demo import usd
    from simulator.wallet_ledger import reconcile_wallet
    from urllib.error import HTTPError

    require(Path(connection.settings_dict['NAME']).resolve() == target, 'Base de ensayo inesperada.')
    services.local_only()
    pool = Pool.objects.get(execution_account='ensayo-atlas-usd')
    roles = ['inversor-a','inversor-b']
    users = {name:get_user_model().objects.get(username=name) for name in roles}
    require(all(pool.members.filter(user=u).exists() for u in users.values()), 'Faltan inversores del ensayo.')
    session = Client(HTTP_HOST='localhost')
    passwords = json.loads(credentials.read_text())['passwords'] if credentials else None
    before = financial_digest(connection.connection)
    observed = {}
    private_rows = {}
    for name, user in users.items():
        wallet = user.wallet
        expected = Counter((t.note, usd(t.amount), usd(t.balance_after)) for t in wallet.transactions.all())
        require(expected and reconcile_wallet(wallet.pk)['ok'], 'Billetera sin conciliar: '+name)
        personal = f'/pamm/inversion/{pool.pk}/'
        ops = f'/staff/ops/pamm/{pool.pk}/'
        session.force_login(user)
        response = session.get(personal)
        require(response.status_code == 200, 'Falta la vista personal: '+name)
        pages = [response.content.decode()]
        for path in (ops, ops+'libro/'):
            require(session.get(path).status_code == 403, 'Permiso de Ops inesperado en la copia.')
        if passwords:
            browser = Browser('http://127.0.0.1:18765')
            browser.login(name, passwords[name])
            pages.append(browser.visit(personal).html)
            for path in (ops, ops+'libro/'):
                try:
                    browser.visit(path)
                except HTTPError as exc:
                    require(exc.code == 403, 'Respuesta de Ops inesperada.')
                else:
                    raise ValueError('El portal permitió acceso a Ops.')
        for html in pages:
            parser = WalletRows()
            parser.feed(html)
            require(parser.seen == 1 and Counter(parser.entries) == expected, 'Movimientos ajenos o ausentes: '+name)
            require('<span>Billetera disponible</span><strong>'+usd(wallet.available_balance)+'</strong>' in html,
                    'Saldo visible distinto del libro.')
        private_rows[name] = set(expected)
        payouts = list(pool.movements.filter(wallet=wallet,kind='rescate',settled=True,cancelled=False,
                                             entry__isnull=False).select_related('entry'))
        require(payouts, 'El historial no tiene rescates pagados: '+name)
        for m in payouts:
            period = pool.periods.get(number=m.period, approved_at__isnull=False)
            paid = m.entry
            note = f'Cierre PAMM {pool.pk}/{period.number} · rescate {m.pk}'
            require(period.prepared_by_id != period.approved_by_id and paid.wallet_id == wallet.pk and
                    paid.amount > 0 and str(paid.amount) == period.statement['payouts'][str(m.pk)] and
                    paid.note == note and wallet.transactions.filter(note=note).count()==1,
                    'Firma o pago histórico inconsistente.')
            # Resend both idempotency keys against the restored database only.
            repeated = services.request_movement(pool.pk,user,m.period,m.kind,m.value,m.key)
            require(repeated.pk == m.pk, 'El reintento creó otra solicitud.')
            for _ in range(2):
                signed = services.approve(pool.pk,period.approved_by,period.number,revision=period.revision)
                require(signed.pk == period.pk, 'El reintento creó otro cierre.')
        observed[name] = {'movimientos_propios':sum(expected.values()),'rescates_reenviados':len(payouts),
                          'billetera':str(wallet.available_balance),'acceso_ops':403}
    a, b = (private_rows[name] for name in roles)
    require(a - b and b - a, 'Se necesitan movimientos distinguibles entre inversores.')
    require(financial_digest(connection.connection) == before, 'Los reintentos cambiaron el libro o las firmas.')
    print(json.dumps({'clientes':observed,'portal_verificado':bool(credentials),'siguiente_periodo':pool.next_period,
                      'pagos_adicionales':0,'firmas_adicionales':0,'huella_financiera':before},ensure_ascii=False))
    connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('--live-profile', type=Path, help='Verificar también el portal privado en el puerto local 18765.')
    args = parser.parse_args()
    os.environ['DJANGO_SETTINGS_MODULE'] = 'pamm_wallet.settings'
    os.umask(0o077)
    with TemporaryDirectory(prefix='pamm-restaurado-') as temp:
        verify(args.snapshot.resolve(strict=True), Path(temp).resolve(), args.live_profile)


if __name__ == '__main__':
    main()

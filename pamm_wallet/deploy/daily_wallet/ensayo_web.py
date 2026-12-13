import os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from decimal import Decimal
root=Path(__file__).resolve().parent
sys.path.insert(0,str(root/'web'))
sys.argv[1:]=['test']
os.environ['DJANGO_SETTINGS_MODULE']='trx_simulator.settings'
from django.conf import settings
settings.DATABASES={'default':{'ENGINE':'django.db.backends.sqlite3','NAME':':memory:'}}
import django
django.setup()
from django.template.loader import get_template
from simulator.wallet_practice import practice_funds
from simulator import pamm_customer_pilot as pilot
wallet=Mock(user_id=4)
wallet.practice_deposits.first.return_value=None
port=Mock()
port.login.return_value=True
resp=Mock(status_code=200, headers={'Content-Type':'application/json'})
port.request.return_value=resp
with patch.object(pilot,'catalog_profile',return_value={'user':'ficticio-prueba','site_user_id':4}),patch.object(pilot,'TrialPortal',return_value=port):
    for total in ['168.00','80.00','31.00','0.00']:
        resp.json.return_value={'investor':'ficticio-prueba','available':total,'reserved':[],'has_profit_credit':bool(Decimal(total))}
        result=practice_funds(wallet)
        assert result==({'available':Decimal(total),'reserved':[]} if Decimal(total) else None)
    resp.json.return_value={'investor':'otra-cuenta','available':'100.00','reserved':[]}
    assert practice_funds(wallet) is None
    port.login.assert_called_with(existing_only=True)
    wallet.practice_deposits.first.return_value=SimpleNamespace(ledger_user='ficticio-prueba')
    assert practice_funds(wallet)=={'unavailable':True}
for file in ['formulario_pamm','cierres_diarios','inversion_cliente','catalogo']:
    get_template('simulator/pamm_demo/adelanto/'+file+'.html')
print('La Wallet personal refleja la ganancia ficticia incluso sin depósito anterior, y exige que coincida su titular.')

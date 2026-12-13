import sys, os
from pathlib import Path
root=Path(__file__).resolve().parent
sys.path.insert(0,str(root/'app'))
os.environ['DJANGO_SETTINGS_MODULE']='pamm_wallet.settings'
def isolated(ev,args):
    if ev in ('socket.connect','socket.sendto','socket.getaddrinfo'):raise OSError('Prueba local')
sys.addaudithook(isolated)
from django.core.management import execute_from_command_line
execute_from_command_line(['manage.py','test','pamm_wallet.test_profit_sharing','pamm_wallet.test_investor_watermark','pamm_wallet.test_weekly_calendar','pamm_wallet.test_redemption_pricing','--noinput','--verbosity=1'])

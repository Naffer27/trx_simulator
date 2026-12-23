"""Run a complete, provider-free cycle in a new disposable SQLite database."""
import json
import os

import django
from django.conf import settings
from django.core.management import call_command


def main():
    if settings.configured or 'DJANGO_SETTINGS_MODULE' in os.environ:
        raise SystemExit('Inicia el ensayo sin ajustes de Django preexistentes.')
    os.environ['DJANGO_SETTINGS_MODULE'] = 'pamm_wallet.settings'
    django.setup()
    from django.db import connections
    from ..services import local_only
    from .cycle import run
    try:
        local_only()
        call_command('migrate', interactive=False, verbosity=0)
        print(json.dumps(run(), ensure_ascii=False, indent=2))
    finally:
        connections.close_all()


if __name__ == "__main__":
    main()

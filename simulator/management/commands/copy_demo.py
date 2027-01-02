import time
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from simulator.copy_trading.engine import tick


class Command(BaseCommand):
    help = "Conciliación independiente del libro virtual COPY, solo fuentes DEMO."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true")

    def handle(self, *args, **opts):
        while True:
            close_old_connections()
            failures = tick()
            if not opts["loop"]:
                if failures:
                    raise CommandError("Ciclos pendientes en COPY DEMO")
                return
            time.sleep(3)

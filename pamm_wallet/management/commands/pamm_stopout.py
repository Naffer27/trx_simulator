from time import sleep
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import Max
from pamm_wallet import services, stopout
from pamm_wallet.models import StopOutPolicy


class Command(BaseCommand):
    help = "Supervisa el margen de las estrategias del terminal de pruebas."
    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, once=False, **options):
        services.local_only()
        while True:
            if not once:
                close_old_connections()
            latest = StopOutPolicy.objects.values("pool_id").annotate(last=Max("pk")).values("last")
            for pool_id in list(StopOutPolicy.objects.filter(pk__in=latest, enabled=True).values_list("pool_id", flat=True)):
                try:
                    count = stopout.evaluate(pool_id)
                    if count:
                        self.stdout.write(f"Estrategia {pool_id}: {count} cierres por margen.")
                except Exception as exc:
                    if once:
                        raise
                    self.stderr.write(f"Error de supervisión en la estrategia {pool_id}: {exc}")
            if once:
                return
            sleep(2)

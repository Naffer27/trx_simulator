from django.core.management.base import BaseCommand
from simulator.hedge_demo import tick


class Command(BaseCommand):
    help = "Un ciclo de cobertura ficticia del libro DEMO. Sin conexión externa."

    def handle(self, **options):
        result = tick()
        if result is None:
            self.stdout.write("DEMO · pausa")
        else:
            self.stdout.write("DEMO · revisar" if result["alert"] else "DEMO · OK")

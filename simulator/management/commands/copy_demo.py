from django.core.management.base import BaseCommand, CommandError
from simulator.copy_trading import engine, worker


class Command(BaseCommand):
    help = "Conciliación independiente del libro virtual COPY, solo fuentes DEMO."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true")

    def handle(self, *args, **opts):
        if opts["loop"]:
            worker.run()
        elif engine.tick():
            raise CommandError("Ciclos pendientes en COPY DEMO")

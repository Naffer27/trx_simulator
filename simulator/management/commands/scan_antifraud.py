from django.core.management.base import BaseCommand, CommandError
from simulator.antifraud import pilot, scan


class Command(BaseCommand):
    help = "Revisa solo los perfiles autorizados. Sin --apply no guarda avisos."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **opts):
        try:
            ids = pilot()
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        results, changed = scan(persist=opts["apply"])
        if not ids:
            self.stdout.write("Observación desactivada. Sin perfiles.")
        else:
            self.stdout.write(f"Coincidencias {len(results)} · casos modificados {changed}")

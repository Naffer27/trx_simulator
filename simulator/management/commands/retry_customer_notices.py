from collections import Counter
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from simulator.models import CustomerNotice
from simulator.onboarding import handoff


class Command(BaseCommand):
    help = "Reintenta únicamente los avisos nuevos que no han entrado en la cola de correo."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Enviar a la cola hasta 100 avisos pendientes")

    def handle(self, *args, **options):
        now = timezone.now()
        due = CustomerNotice.objects.filter(state="pending", due_at__lte=now)
        if not options["apply"]:
            self.stdout.write(f"Pendientes {due.count()} · agotados {CustomerNotice.objects.filter(state='failed').count()}")
            return
        ids = list(due.order_by("due_at", "pk").values_list("pk", flat=True)[:100])
        counts = Counter(handoff(pk) for pk in ids)
        CustomerNotice.objects.filter(
            state__in=["queued", "cancelled"], created_at__lt=now - timedelta(days=30)
        ).delete()
        if counts:
            self.stdout.write(str(dict(counts)))

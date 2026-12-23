"""Opt-in upgrade of the two existing Money demo products. Never reseed real products."""
import json
import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from simulator.demo_terms import DEMO_CODES, DEMO_LEVERAGE, DEMO_SYMBOLS, has_demo_catalogue
from simulator.models import AccountProduct


class Command(BaseCommand):
    help = "Preview DEMO defaults. Use --apply --backup PATH to update the catalogue only."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--backup", type=Path)

    @transaction.atomic
    def handle(self, *args, **options):
        products = AccountProduct.objects.filter(
            family=AccountProduct.FAMILY_DEMO, product_type=AccountProduct.TYPE_DEMO,
            code__in=DEMO_CODES, is_active=True,
        ).order_by("code")
        if options["apply"]:
            products = products.select_for_update(nowait=True)
        before = list(products.values("pk", "code", "max_leverage", "allowed_symbols"))
        if len(before) != len(DEMO_CODES):
            raise CommandError("Check the active DEMO products before continuing.")
        if all(p["max_leverage"] == DEMO_LEVERAGE and has_demo_catalogue(p["allowed_symbols"])
               for p in before):
            self.stdout.write("DEMO already configured")
            return
        for p in before:
            if (p["max_leverage"] not in (100, DEMO_LEVERAGE)
                    or (p["allowed_symbols"] is not None
                        and not has_demo_catalogue(p["allowed_symbols"]))):
                raise CommandError("Custom demo restrictions found. No change.")
        self.stdout.write(f"DEMO 1:{DEMO_LEVERAGE} / {len(DEMO_SYMBOLS)} instruments")
        if not options["apply"]:
            return
        backup = options["backup"]
        if not backup:
            raise CommandError("A new --backup file is required.")
        with os.fdopen(os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            json.dump(before, f)
            f.flush()
            os.fsync(f.fileno())
        if json.loads(backup.read_text()) != before:
            raise CommandError("DEMO backup verification failed.")
        changed = products.filter(pk__in=[p["pk"] for p in before]).update(
            max_leverage=DEMO_LEVERAGE, allowed_symbols=sorted(DEMO_SYMBOLS),
        )
        if changed != len(before):
            raise CommandError("DEMO catalogue changed concurrently.")
        self.stdout.write("DEMO catalogue updated")

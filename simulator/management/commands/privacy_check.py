"""Read-only inventory. Use --files only within an authorized recovery environment."""
import os
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.views.decorators.debug import sensitive_variables

from simulator import privacy_vault as vault
from simulator.models import KYCProfile
from simulator.privacy import technical
from simulator.privacy_models import PrivacyVersion


class Command(BaseCommand):
    help = "Diagnóstico sin eliminación. --files comprueba referencias y recuperación en una copia."

    def add_arguments(self, parser):
        parser.add_argument("--files", action="store_true")

    def handle(self, *args, **options):
        stats = technical()
        self.stdout.write("Solo lectura · sesiones {sessions} · actividad {leases} · desafíos {challenges} vencidos".format(**stats))
        if not options["files"]:
            return
        if settings.APP_ENV != "development":
            raise CommandError("La verificación de archivos requiere una copia de desarrollo aislada.")
        try:
            self.check_files()
        except (OSError, KeyError, ValueError, vault.VaultUnavailable):
            raise CommandError("No se pudo verificar la recuperación completa. Conserva todos los archivos.") from None

    @sensitive_variables()
    def check_files(self):
        root = Path(settings.MEDIA_ROOT).resolve(strict=True)
        paths = set()
        for p in KYCProfile.objects.only("id","document_number",*vault.FIELDS).iterator():
            paths.update(vault.paths(p).values())
            if vault.protected(p):
                if vault.metadata(vault.version(p),vault.ring())["files"] != vault.paths(p):
                    raise CommandError("Referencias inconsistentes.")
        for v in PrivacyVersion.objects.iterator():
            cipher = vault.ring()
            names = vault.metadata(v,cipher)["files"]
            if v.originals != len(names):
                raise CommandError("Versión incompleta.")
            for key,name in names.items():
                paths.add(name)
                if v.encrypted_files:
                    path = root/name
                    if not path.resolve(strict=True).is_relative_to(root) or path.is_symlink():
                        raise CommandError("Ruta no verificable.")
                    vault.unseal(cipher, vault.label(v.profile_id,v.token)+"/"+key,path.read_bytes())
        found = set()
        def failed(error):
            raise error
        if not paths and not (root/"kyc").exists():
            self.stdout.write("Sin referencias ni archivos de identidad.")
            return
        for folder, children, files in os.walk(root/"kyc", onerror=failed):
            if any((Path(folder)/n).is_symlink() for n in ["",*files,*children]):
                raise CommandError("No se siguen enlaces en el inventario.")
            found.update((Path(folder)/n).relative_to(root).as_posix() for n in files)
        self.stdout.write(f"Referencias {len(paths)} · sin referencia {len(found-paths)} · ausentes {len(paths-found)}")
        if paths-found:
            raise CommandError("Faltan originales.")

"""Operator tools for signed evidence files. Does not expose raw events in stdout."""
import os
import stat
import uuid
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from simulator import retention as r


class Command(BaseCommand):
    help = "Verificar, recuperar o rotar un lote de auditoría. Nunca reenvía operaciones."

    def add_arguments(self, parser):
        parser.add_argument("operation", choices=("verify", "export", "restore", "retire", "retry"))
        parser.add_argument("--file")
        parser.add_argument("--batch", type=uuid.UUID)
        parser.add_argument("--confirm", type=uuid.UUID)

    def handle(self, operation, **options):
        if operation == "retry":
            self.stdout.write(f"Recuperados {r.recover()}")
            return
        try:
            file = Path(options["file"])
            r.require(file.is_absolute() and file.resolve() == file and
                      file.parent.stat().st_uid == os.geteuid() and not file.parent.stat().st_mode & 0o077)
            if operation == "export":
                with transaction.atomic():
                    batch = r.AuditBatch.objects.select_for_update().get(pk=options["batch"])
                    token = r.export_batch(batch)
                    r.activity(None, "export_file", batch.pk)
                    with os.fdopen(os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
                        out.write(token)
                        out.flush()
                        os.fsync(out.fileno())
                    check, _ = r.decode_batch(file.read_text())
                    r.require(check.digest == batch.digest)
            else:
                s = file.stat()
                r.require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == os.geteuid()
                          and not s.st_mode & 0o077)
                token = file.read_text()
                batch, _ = r.decode_batch(token)
                if operation in ("restore", "retire"):
                    r.require(options["confirm"] == batch.pk)
                    if operation == "restore":
                        r.restore(token)
                    else:
                        r.retire(token)
                else:
                    r.activity(None, "verify_file", batch.pk)
            self.stdout.write(f"Lote {batch.pk} · {batch.size} evidencias · {operation} OK")
        except Exception as exc:
            raise CommandError("Se detuvo la operación. Compruebe archivo, estado y autorizaciones.") from exc

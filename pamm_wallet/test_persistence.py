import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from .persistent import DATABASE, PROFILE, load_profile


class PersistentStageTests(TestCase):
    def test_second_start_preserves_users_wallets_and_signed_closures(self):
        # Exercise the real CLI in fresh processes. Replace only its blocking HTTP server.
        start = """
from unittest.mock import patch
from pamm_wallet.__main__ import main
with patch('pamm_wallet.__main__.serve'):
    main()
"""
        settle = """
from django.contrib.auth import get_user_model
from pamm_wallet.models import Pool
from pamm_wallet.rehearsal import verify
verify(Pool.objects.get(pk=1), {u.username: u for u in get_user_model().objects.all()})
"""
        def snapshot(directory):
            with sqlite3.connect((directory / DATABASE).as_uri() + "?mode=ro", uri=True) as db:
                return list(db.iterdump())

        with TemporaryDirectory() as tmp:
            directory = Path(tmp) / "stage"
            def run(program):
                return subprocess.run(
                    [sys.executable, "-B", "-c", program, "--persistente", str(directory)],
                    cwd=Path(__file__).resolve().parents[1], check=True,
                    capture_output=True, text=True, timeout=90,
                )

            self.assertIn("Rescate $10.800", run(start + settle).stdout)
            profile = (directory / PROFILE).read_bytes()
            self.assertTrue(json.loads(profile)["initialized"])
            settled = snapshot(directory)
            run(start)
            self.assertEqual((directory / PROFILE).read_bytes(), profile)
            self.assertEqual(snapshot(directory), settled)
            (directory / DATABASE).unlink()
            with self.assertRaisesRegex(ValueError, "Falta la base"):
                load_profile(directory, create=True)

    def test_unmanaged_directory_is_left_intact(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / DATABASE).write_bytes(b"otra base")
            with self.assertRaisesRegex(ValueError, "carpeta vacía"):
                load_profile(directory, create=True)
            self.assertEqual((directory / DATABASE).read_bytes(), b"otra base")
            self.assertFalse((directory / PROFILE).exists())

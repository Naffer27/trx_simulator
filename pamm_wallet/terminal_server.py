"""Start the private MB Charts trial with a dedicated persistent database."""
import argparse
import os
from pathlib import Path
from . import persistent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--port", type=int, default=18766)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ["DJANGO_SETTINGS_MODULE"] = "pamm_wallet.settings"
    import django
    from django.conf import settings
    from .__main__ import serve

    directory = args.directory.resolve()
    marker = directory / "terminal-sandbox"
    with persistent.stage_lock(directory) as owner:
        if not owner:
            raise SystemExit("La base del terminal ya está en uso.")
        if any(directory.iterdir()) and not marker.is_file():
            raise SystemExit("Selecciona una carpeta nueva para el terminal de pruebas.")
        if not marker.exists():
            profile = persistent.load_profile(directory, create=True)
            marker.touch(mode=0o600)
        else:
            profile = persistent.load_profile(directory, create=False)
        persistent.configure(directory, profile)
        settings.SESSION_COOKIE_NAME = "mb_terminal_trial"
        settings.CSRF_COOKIE_NAME = "mb_terminal_trial_csrf"
        django.setup()
        persistent.initialize(directory, profile)
        from .terminal_venue import ADAPTER
        settings.PAMM_CERTIFICATION_ADAPTERS = {"ensayo-atlas-usd": ADAPTER}
        serve(args.port, {}, False, directory=directory)


if __name__ == "__main__":
    main()

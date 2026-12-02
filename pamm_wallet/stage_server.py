"""Private single-instance rehearsal on the VPS, reached through an SSH tunnel."""
import argparse
import os
from pathlib import Path

from . import persistent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    os.environ["DJANGO_SETTINGS_MODULE"] = "pamm_wallet.settings"
    os.umask(0o077)
    from django.conf import settings
    import django
    from .__main__ import serve

    directory = args.directory.resolve()
    with persistent.stage_lock(directory) as owner:
        if not owner:
            raise SystemExit("Otra instancia utiliza la base de pruebas.")
        profile = persistent.load_profile(directory, create=True)
        persistent.configure(directory, profile)
        settings.SESSION_COOKIE_NAME = "pamm_vps_trial_session"
        settings.CSRF_COOKIE_NAME = "pamm_vps_trial_csrf"
        django.setup()
        persistent.initialize(directory, profile)
        # Do not pass passwords to the server logger, including when launched from a TTY.
        serve(18765, {}, False, directory=directory)


if __name__ == "__main__":
    main()

"""Start the local PAMM rehearsal. Use --persistente to retain balances and closures."""
import argparse
import errno
import os
from pathlib import Path
import sys
from wsgiref.simple_server import make_server

from . import persistent


def show_access(address, passwords, open_browser, *, saved=None):
    print(f"Panel de pruebas: {address}", flush=True)
    if saved:
        print(f"Los datos del ensayo se conservan en {saved}", flush=True)
    else:
        print("Los datos temporales se descartan al salir con Ctrl+C.", flush=True)
    if saved is None or sys.stdout.isatty() or open_browser:
        for name, password in passwords.items():
            print(f"{name:12}  {password}", flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(address)


def serve(port, passwords, open_browser, *, directory=None):
    from django.core.wsgi import get_wsgi_application
    from django.contrib.staticfiles.handlers import StaticFilesHandler
    with make_server("127.0.0.1", port, StaticFilesHandler(get_wsgi_application())) as server:
        show_access(f"http://127.0.0.1:{server.server_port}/", passwords, open_browser, saved=directory)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def run_persistent(directory, open_browser):
    import django
    os.umask(0o077)
    directory = directory.expanduser().absolute()
    with persistent.stage_lock(directory) as owner:
        directory = directory.resolve()
        profile = persistent.load_profile(directory, create=owner)
        if not owner:
            if not profile["initialized"]:
                raise ValueError("El ensayo se está inicializando en otra ventana.")
            show_access(f"http://127.0.0.1:{persistent.PORT}/", profile["passwords"], open_browser, saved=directory)
            return
        persistent.configure(directory, profile)
        django.setup()
        persistent.initialize(directory, profile)
        serve(persistent.PORT, profile["passwords"], open_browser, directory=directory)


def main():
    parser = argparse.ArgumentParser(description="Billeteras PAMM de prueba en tu equipo.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--verify", action="store_true", help="Prueba un cierre y rescate en una base temporal.")
    modes.add_argument("--persistente", nargs="?", metavar="CARPETA", type=Path,
                       const=Path.home() / "Library/Application Support/Money Broker/PAMM pruebas",
                       help="Conserva el ensayo entre reinicios en una carpeta privada.")
    parser.add_argument("--open", action="store_true", help="Abre el panel en el navegador.")
    args = parser.parse_args()
    os.environ["DJANGO_SETTINGS_MODULE"] = "pamm_wallet.settings"
    if args.persistente:
        try:
            run_persistent(args.persistente, args.open)
        except ValueError as exc:
            parser.exit(1, f"{exc}\n")
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            parser.exit(1, f"El puerto {persistent.PORT} está ocupado por otro servicio.\n")
        return

    import django
    django.setup()
    from django.core.management import call_command
    from .rehearsal import seed, verify
    call_command("migrate", interactive=False, verbosity=0)
    passwords = persistent.new_passwords()
    pool, users = seed(passwords)
    if args.verify:
        verify(pool, users)
    else:
        serve(0, passwords, args.open)


if __name__ == "__main__":
    main()

"""Private state for the loopback PAMM rehearsal. Independent of broker settings."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import tempfile

PORT = 8765
ROLES = ("inversor-a", "inversor-b", "inversor-c", "master", "operador", "revisor")
PROFILE = "instancia-pamm.json"
DATABASE = "pamm.sqlite3"


def new_passwords():
    return {name: secrets.token_hex(8) for name in ROLES}


@contextmanager
def stage_lock(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ValueError("Selecciona una carpeta privada del usuario para el ensayo PAMM.")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def save_profile(directory, profile):
    # Keep the previous complete profile if an initialisation or disk write fails.
    fd, name = tempfile.mkstemp(dir=directory, prefix=".pamm-profile-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(profile, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, directory / PROFILE)
    finally:
        Path(name).unlink(missing_ok=True)


def load_profile(directory, *, create):
    file = directory / PROFILE
    if not file.exists():
        if not create or any(directory.iterdir()):
            raise ValueError("Falta el perfil del ensayo. Selecciona su carpeta original o una carpeta vacía.")
        profile = {"format": 1, "initialized": False, "secret": secrets.token_urlsafe(48),
                   "passwords": new_passwords()}
        save_profile(directory, profile)
    else:
        if file.is_symlink() or not file.is_file():
            raise ValueError("El perfil del ensayo debe ser un archivo local.")
        profile = json.loads(file.read_text(encoding="utf-8"))
        if (profile.get("format") != 1 or type(profile.get("initialized")) is not bool
                or not profile.get("secret") or set(profile.get("passwords", {})) != set(ROLES)):
            raise ValueError("El perfil del ensayo está incompleto.")
    db = directory / DATABASE
    if db.is_symlink() or (profile["initialized"] and (not db.is_file() or not db.stat().st_size)):
        raise ValueError("Falta la base del ensayo inicializado. Recupera el archivo original antes de abrirlo.")
    return profile


def configure(directory, profile):
    from django.conf import settings
    # django.setup() has not run yet. Keep the test DB temporary as in the isolated settings.
    config = directory / "pamm-certificacion.json"
    adapters = {}
    if config.exists() or config.is_symlink():
        import stat
        info = config.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("La configuración del proveedor debe ser un archivo privado del ensayo.")
        adapters = json.loads(config.read_text(encoding="utf-8"))
        if not isinstance(adapters, dict) or any(
                not isinstance(name, str) or not name.strip() or not isinstance(path, str)
                or not path or not all(part.isidentifier() for part in path.split(".")) or "." not in path
                for name, path in adapters.items()):
            raise ValueError("Asigna cada cuenta de certificación a la función de su conector.")
    settings.PAMM_CERTIFICATION_ADAPTERS = adapters
    settings.PAMM_LOCAL_DATABASE_DIR = directory
    settings.DATABASES["default"]["NAME"] = str(directory / DATABASE)
    settings.SECRET_KEY = profile["secret"]
    settings.SESSION_COOKIE_NAME = "pamm_stage_session"
    settings.CSRF_COOKIE_NAME = "pamm_stage_csrf"


def initialize(directory, profile):
    from django.core.management import call_command
    from .models import Pool
    from .rehearsal import seed
    from .services import local_only

    local_only()
    call_command("migrate", interactive=False, verbosity=0)
    # seed() commits the pool, wallets, opening movements and first close atomically.
    # If the process stopped between that commit and the marker, reuse the existing pool.
    if not Pool.objects.filter(pk=1, execution_account="ensayo-atlas-usd").exists():
        if profile["initialized"]:
            raise ValueError("La cuenta del ensayo no aparece en la base guardada.")
        seed(profile["passwords"])
    if not profile["initialized"]:
        profile["initialized"] = True
        save_profile(directory, profile)

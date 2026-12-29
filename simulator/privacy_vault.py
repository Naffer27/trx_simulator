"""Protect future web submissions. Read historical formats without converting in place."""
import json
import re
import stat
import uuid
from io import BytesIO
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.files.base import ContentFile
from django.http import FileResponse
from django.views.decorators.debug import sensitive_variables

from .privacy_models import PrivacyVersion

FIELDS = ("document_front", "document_back", "selfie")
KEYRING = Path("/etc/money-kyc/identity.keys")
MARK = "protected:"
SUFFIX = ".mb37"


class VaultUnavailable(Exception):
    pass


def required():
    return settings.APP_ENV != "development" or bool(getattr(settings, "PRIVACY_TEST_KEYS", ()))


@sensitive_variables()
def ring():
    # Existing protected KYC key stays readable for the first generation.
    # Operators can prepend dedicated keys. Never accept a plaintext fallback.
    from .residence import _cipher
    try:
        if settings.APP_ENV == "development":
            keys = [Fernet(k) for k in getattr(settings, "PRIVACY_TEST_KEYS", ())]
        else:
            base = _cipher()
            if base is None:
                raise VaultUnavailable
            keys = []
            try:
                meta = KEYRING.lstat()
            except FileNotFoundError:
                pass
            else:
                if (meta.st_uid != 0 or not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
                        or stat.S_IMODE(meta.st_mode) not in (0o600, 0o640)):
                    raise VaultUnavailable
                keys = [Fernet(k.strip()) for k in KEYRING.read_bytes().splitlines() if k.strip()]
                if not keys:
                    raise VaultUnavailable
            keys.append(base)
        return MultiFernet(keys)
    except (OSError, ValueError, TypeError) as err:
        raise VaultUnavailable from err


def seal(cipher, label, data):
    return cipher.encrypt(("money.identity.1/" + label + "\n").encode() + data)


@sensitive_variables()
def unseal(cipher, label, data):
    try:
        header, raw = cipher.decrypt(bytes(data)).split(b"\n", 1)
        if header != ("money.identity.1/" + label).encode():
            raise VaultUnavailable
        return raw
    except (InvalidToken, TypeError, ValueError) as err:
        raise VaultUnavailable from err


def protected(p):
    return bool(re.fullmatch(r"protected:[a-f0-9]{32}", p.document_number or "")
                and p.document_front.name and p.document_front.name.endswith(SUFFIX))


def label(pk, token):
    return f"{pk}/{token.hex}"


def paths(p):
    return {field: getattr(p, field).name for field in FIELDS if getattr(p, field)}


def version(p):
    try:
        return PrivacyVersion.objects.get(profile_id=p.pk,token=p.document_number[len(MARK):])
    except PrivacyVersion.DoesNotExist as err:
        raise VaultUnavailable from err


@sensitive_variables()
def metadata(v, cipher):
    try:
        return json.loads(unseal(cipher, label(v.profile_id, v.token), v.sealed))
    except (TypeError, ValueError) as exc:
        raise VaultUnavailable from exc


@sensitive_variables()
def number(p):
    if not protected(p):
        if p.document_front and p.document_front.name.endswith(SUFFIX):
            raise VaultUnavailable
        return p.document_number
    info = metadata(version(p), ring())
    if info["files"] != paths(p):
        raise VaultUnavailable
    return info["number"]


def masked(p):
    return "••••••" if (p.document_number or protected(p)) else "Sin número declarado"


@sensitive_variables()
def prepare(p, cipher):
    # KYC view owns the row lock and transaction. Snapshot names before the form
    # overwrites the record. Original filenames are never metadata in the clear.
    from .models import KYCProfile
    if not p.pk or not p.document_front or getattr(p.document_front, "_committed", False):
        raise VaultUnavailable
    previous = KYCProfile.objects.get(pk=p.pk)
    prior = paths(previous)
    if prior and protected(previous):
        if metadata(version(previous),cipher)["files"] != prior:
            raise VaultUnavailable
    elif prior:
        remember(previous, cipher, uuid.uuid4(), previous.document_number, {}, False)
    token = uuid.uuid4()
    extensions = {}
    for field in FIELDS:
        upload = getattr(p, field)
        if not upload:
            continue
        extensions[field] = Path(upload.name).suffix.lower()
        upload.seek(0)
        data = seal(cipher, label(p.pk, token) + "/" + field, upload.read())
        setattr(p, field, ContentFile(data, name=uuid.uuid4().hex + SUFFIX))
    p._privacy_version = (cipher, token, p.document_number, extensions, True)
    p.document_number = MARK + token.hex


@sensitive_variables()
def remember(p, cipher, token, raw_number, extensions, encrypted_files):
    names = paths(p)
    body = json.dumps({"number":raw_number, "files":names, "extensions":extensions}).encode()
    PrivacyVersion.objects.create(profile_id=p.pk, submitted=p.submitted_at, token=token,
        originals=len(names), encrypted_files=encrypted_files, sealed=seal(cipher,label(p.pk,token),body))


def submitted(p):
    if hasattr(p, "_privacy_version"):
        remember(p, *p._privacy_version)
        del p._privacy_version


@sensitive_variables()
def original(p, field, path):
    v = version(p)
    cipher = ring()
    info = metadata(v, cipher)
    if not v.encrypted_files or info["files"].get(field) != getattr(p,field).name:
        raise VaultUnavailable
    ext = info["extensions"][field]
    mime = {".png":"image/png", ".jpg":"image/jpeg", ".jpeg":"image/jpeg", ".pdf":"application/pdf"}[ext]
    body = unseal(cipher, label(p.pk, v.token) + "/" + field, Path(path).read_bytes())
    return FileResponse(BytesIO(body),filename="identidad" + ext,content_type=mime)

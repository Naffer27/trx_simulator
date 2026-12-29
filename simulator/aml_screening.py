"""Offline comparisons. Candidates require human disposition. Never post money or approve KYC."""
import csv
import io
import json
import logging
import re
import unicodedata
from datetime import date

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from . import aml
from .aml_models import AMLCheck, AMLSource, ComplianceAlert as Alert, DueDiligence as Review
from .models import KYCProfile

HEADER = ("id", "name", "aliases", "birth", "country", "document")
LIMIT = 8 * 1024 * 1024
KINDS = {"pep", "sanctions"}


def normalize(name):
    clean = unicodedata.normalize("NFKD", name.casefold())
    clean = "".join(c for c in clean if not unicodedata.combining(c))
    return " ".join(sorted(re.findall(r"[^\W_]+", clean)))


def document(value):
    return "".join(c for c in value.casefold() if c.isalnum())


@sensitive_variables()
def parse(raw):
    if not raw or len(raw) > LIMIT or b"\0" in raw:
        raise ValueError
    records = []
    seen = set()
    reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    if tuple(next(reader, ())) != HEADER:
        raise ValueError
    for fields in reader:
        if len(fields) != len(HEADER) or len(records) >= 50000:
            raise ValueError
        ref, name, aliases, dob, country, doc = (s.strip() for s in fields)
        names = [name] + (aliases.split("|") if aliases else [])
        if (not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,72}", ref) or ref in seen
                or any(not normalize(n) or len(n) > 240 for n in names)
                or len(names) > 30 or len(doc) > 100 or (doc and not document(doc))
                or (country and country not in aml.COUNTRIES)
                or (dob and (date.fromisoformat(dob).isoformat() != dob or date.fromisoformat(dob) > timezone.localdate()))):
            raise ValueError
        seen.add(ref)
        records.append([ref, names, dob, country, doc])
    if not records:
        raise ValueError
    return records


def compare(records, name, birth, country, number):
    """Never discard a name match just because a secondary attribute is different."""
    key, doc = normalize(name), document(number)
    tokens = set(key.split())
    matches = []
    for ref, names, dob, iso, identifier in records:
        reasons = []
        for i, candidate in enumerate(names):
            alt = normalize(candidate)
            if key and key == alt:
                reasons.append("alias" if i else "nombre")
                break
            subset = set(alt.split())
            if min(len(tokens), len(subset)) >= 2 and (tokens <= subset or subset <= tokens):
                reasons.append("nombre parcial")
                break
        if doc and doc == document(identifier):
            reasons.append("documento")
        if not reasons:
            continue
        for label, a, b in (("nacimiento", birth, dob), ("país", country, iso), ("documento", doc, document(identifier))):
            if a and b and label not in reasons:
                reasons.append(label + (" coincide" if a == b else " distinto"))
        matches.append({"reference": ref, "signals": ", ".join(reasons)})
    return matches


def catalog(lock=False):
    qs = AMLSource.objects.defer("payload").order_by("pk")
    if lock:
        qs = qs.select_for_update()
    else:
        qs = qs.filter(approved__isnull=False)
    latest = {(s.kind, s.authority): s for s in qs if s.approved}
    return list(latest.values())


def ready(sources):
    today = timezone.localdate()
    return ({s.kind for s in sources} == KINDS
            and all(s.issued <= today <= s.valid_until for s in sources))


def problem(row, profile):
    if not profile.is_approved or not normalize(profile.legal_name):
        return "Comprueba la identidad y el nombre legal."
    if not row.country or aml.country_code(profile.country) != row.country:
        return "El país cambió o falta por confirmar. Solicita otra declaración."
    if row.expires and row.expires < timezone.localdate():
        return "El documento venció."
    if profile.submitted_at and profile.submitted_at > row.submitted_at:
        return "Se actualizó el expediente de identidad."
    return ""


def binding(row, profile, sources):
    today = timezone.localdate()
    values = [row.pk, profile.pk, profile.status, profile.legal_name, profile.country,
              profile.document_type, profile.document_number, str(profile.submitted_at),
              str(row.expires), problem(row, profile),
              [(s.pk, s.digest, s.valid_until >= today) for s in sources]]
    return salted_hmac("money.aml.snapshot", json.dumps(values), algorithm="sha256").hexdigest()


def current_check(row, profile, sources):
    latest = AMLCheck.objects.filter(review_id=row.pk).order_by("-id").first()
    if not latest or latest.fingerprint != binding(row, profile, sources):
        return None
    if row.next_check and timezone.localdate(latest.created) < row.next_check <= timezone.localdate():
        return None
    return latest


def snapshot(check):
    return aml.decrypt(f"aml-screen:{check.review_id}:{check.binding}", check.evidence)[0]


@sensitive_variables()
def inspect(row, profile, sources, cache=None):
    """Caller holds the profile and declaration locks, in that order."""
    if profile.pk != row.profile_id or profile.declarations.filter(pk__gt=row.pk).exists():
        raise ValueError("Se requiere el último expediente.")
    existing = current_check(row, profile, sources)
    if existing:
        return existing
    fingerprint = binding(row, profile, sources)
    previous = AMLCheck.objects.filter(review_id=row.pk).order_by("-id").values_list("pk", flat=True).first()
    key = salted_hmac("money.aml.sequence", f"{fingerprint}:{previous}", algorithm="sha256").hexdigest()
    info, _ = aml.details(row)
    cache = {} if cache is None else cache
    from .privacy_vault import number, VaultUnavailable
    try:
        document_id = number(profile)
    except VaultUnavailable:
        raise ValueError("No se puede comprobar la identidad protegida.")
    reports = []
    for source in sources:
        if source.pk not in cache:
            cache[source.pk] = aml.decrypt("aml-list:" + source.digest, source.payload)[0]
        hits = compare(cache[source.pk], profile.legal_name, info["birth"], row.country, document_id)
        reports.append(dict(authority=source.authority, kind=source.kind, version=source.version,
                            digest=source.digest, issued=str(source.issued), expires=str(source.valid_until),
                            matches=hits))
    candidate = any(r["matches"] for r in reports)
    complete = ready(sources) and not problem(row, profile)
    check = AMLCheck.objects.create(
        review_id=row.pk, binding=key, fingerprint=fingerprint, complete=bool(complete), candidate=candidate,
        evidence=aml.encrypt(f"aml-screen:{row.pk}:{key}", reports))
    if candidate or not complete or row.state == "done":
        rule = Alert.Rule.MATCH if candidate else Alert.Rule.REVIEW
        aml.flag(profile.user_id, rule, f"screen:{row.pk}:{check.pk}")
    return check


def periodic():
    """Only refresh cases explicitly enrolled by a reviewer. No historical enrolment."""
    failures = 0
    tracked = AMLCheck.objects.filter(review_id=OuterRef("pk"))
    newer = Review.objects.filter(profile_id=OuterRef("profile_id"), pk__gt=OuterRef("pk"))
    targets = Review.objects.filter(Exists(tracked), ~Exists(newer)).order_by("pk")
    cache = {}
    for pk, profile_id, user_id in targets.values_list("pk", "profile_id", "profile__user_id").iterator(chunk_size=100):
        try:
            with transaction.atomic():
                profile = KYCProfile.objects.select_for_update().get(pk=profile_id)
                row = Review.objects.select_for_update().get(pk=pk)
                if profile.declarations.filter(pk__gt=pk).exists():
                    continue
                inspect(row, profile, catalog(lock=True), cache)
        except Exception:
            failures += 1
            logging.getLogger(__name__).error("Cotejo AML pendiente. Reintento en el próximo ciclo.")
            try:
                last = AMLCheck.objects.filter(review_id=pk).order_by("-pk").values_list("pk", flat=True).first()
                if last:
                    aml.flag(user_id, Alert.Rule.REVIEW, f"screen:error:{pk}:{last}")
            except Exception:
                logging.getLogger(__name__).error("No se pudo registrar el aviso de cotejo AML.")
    return failures


def lab():
    records = [["P-1", ["María Prueba", "M. Prueba"], "1980-01-01", "CO", "LAB23"]]
    cases = [("Nombre y acentos", "Maria Prueba", "", True),
             ("Alias", "Prueba M", "", True), ("Documento", "Otro nombre", "LAB-23", True),
             ("Nombre compuesto", "Ana María Prueba", "", True),
             ("Homónimo con fecha distinta", "María Prueba", "", True),
             ("Sin similitud", "Persona ficticia", "", False)]
    return [(title, bool(compare(records, name, "1981-03-04", "ES", doc)) == expected)
            for title, name, doc, expected in cases]

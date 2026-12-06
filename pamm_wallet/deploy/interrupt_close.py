"""Crash and retry a prepared PAMM settlement using only the isolated SQLite rehearsal."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import traceback


def require(condition, message):
    if not condition:
        raise ValueError(message)


def configure(state):
    from pamm_wallet import persistent

    require(os.geteuid() != 0, "Ejecuta el ensayo con el usuario de pruebas.")
    require(state.is_dir() and state.stat().st_uid == os.getuid() and not state.stat().st_mode & 0o077,
            "Se requiere el directorio privado del usuario del ensayo.")
    require(os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pamm_wallet.settings") == "pamm_wallet.settings",
            "Se requieren los ajustes aislados.")
    profile = persistent.load_profile(state, create=False)
    require(profile["initialized"], "El ensayo todavía no está inicializado.")
    persistent.configure(state, profile)
    import django
    django.setup()
    from pamm_wallet.services import local_only
    local_only()
    return profile


def select_draft(fund, number, revision):
    from django.db.models import F
    from pamm_wallet.models import Period

    candidates = Period.objects.filter(withdrawn_at__isnull=True)
    if fund is not None:
        candidates = candidates.filter(pool__name=fund)
    if number is None:
        candidates = candidates.filter(number=F("pool__next_period"), approved_at__isnull=True)
    else:
        candidates = candidates.filter(number=number)
    if revision is not None:
        candidates = candidates.filter(revision=revision)
    matches = list(candidates.select_related("pool", "prepared_by", "approved_by")[:2])
    require(len(matches) == 1, "Selecciona un borrador único con --fund y, si corresponde, --period y --revision.")
    return matches[0]


def backup(state, destination):
    from pamm_wallet import persistent

    source = sqlite3.connect((state / persistent.DATABASE).as_uri() + "?mode=ro", uri=True)
    target = sqlite3.connect(destination / persistent.DATABASE)
    try:
        source.backup(target)
        require(target.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Falló la integridad del respaldo.")
        require(not target.execute("PRAGMA foreign_key_check").fetchone(), "Fallaron las referencias del respaldo.")
    finally:
        source.close()
        target.close()
    shutil.copyfile(state / persistent.PROFILE, destination / persistent.PROFILE)


def fingerprint(query):
    digest = hashlib.sha256()
    for row in query.order_by("pk").values().iterator():
        digest.update(json.dumps(row, sort_keys=True, default=str, separators=(",", ":")).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def snapshot():
    from django.db import transaction
    from pamm_wallet.models import Lot, Movement, Period, Pool, TrialPayment
    from simulator.models import BrokerLedger, Deposit, PayoutAttempt, PayoutWebhookEvent, Wallet, WalletTransaction, WithdrawalRequest
    from simulator.wallet_ledger import reconcile_wallet

    external = (Deposit, TrialPayment, WithdrawalRequest, PayoutAttempt, PayoutWebhookEvent)
    with transaction.atomic():
        balances = {}
        for w in Wallet.objects.all():
            require(reconcile_wallet(w.pk)["ok"], f"La billetera {w.pk} tiene una diferencia en el libro.")
            balances[w.pk] = w.available_balance
        hashes = {m.__name__: fingerprint(m.objects.all()) for m in (Pool, Lot, Movement, Period, Wallet, WalletTransaction)}
        payments = {m.__name__: fingerprint(m.objects.all()) for m in external}
        payments["BrokerLedger"] = fingerprint(BrokerLedger.objects.exclude(revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE))
        hashes["PammBrokerLedger"] = fingerprint(BrokerLedger.objects.filter(revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE))
        return balances, hashes, payments


def crash_after_writes(draft, reviewer, expected_credits):
    """Exit this fork only, after the final Period UPDATE but before the outer atomic commit."""
    from django.db import connection, connections
    from django.db.models.signals import post_save
    from pamm_wallet.models import Period
    from pamm_wallet.services import approve
    from simulator.models import WalletTransaction

    connections.close_all()
    pid = os.fork()
    if pid == 0:
        try:
            def cut(sender, instance, **kwargs):
                if instance.pk != draft.pk or instance.approved_by_id != reviewer.pk:
                    return
                require(connection.in_atomic_block and not connection.get_autocommit(),
                        "El corte debe producirse dentro de la transacción.")
                ids = list(WalletTransaction.objects.filter(note__startswith=f"Cierre PAMM {draft.pool_id}/{draft.number} · ").values_list("pk", flat=True))
                require(len(ids) == expected_credits, "Los abonos aún no están escritos dentro de la transacción.")
                print(f"Interrupción antes de COMMIT: {len(ids)} abonos escritos y segunda firma escrita.", flush=True)
                os._exit(75)

            post_save.connect(cut, sender=Period, weak=False)
            approve(draft.pool_id, reviewer, draft.number, revision=draft.revision)
        except BaseException:
            traceback.print_exc()
        os._exit(1)
    _, status = os.waitpid(pid, 0)
    require(os.waitstatus_to_exitcode(status) == 75, "El proceso de ensayo no alcanzó el punto de interrupción.")


def verify_committed(draft, reviewer, before, after):
    from pamm_wallet.models import Period
    from simulator.models import BrokerLedger, WalletTransaction

    prepared = (draft.prepared_by_id, draft.prepared_at)
    draft.refresh_from_db()
    pool = draft.pool
    pool.refresh_from_db()
    report = draft.statement
    require(prepared == (draft.prepared_by_id, draft.prepared_at) and draft.approved_by_id == reviewer.pk
            and draft.approved_at is not None and draft.prepared_by_id != reviewer.pk, "Firmas incorrectas.")
    require(Period.objects.filter(pool=pool, number=draft.number, approved_at__isnull=False).count() == 1,
            "Cantidad inesperada de cierres firmados.")
    require(pool.next_period == draft.number + 1 and pool.equity == Decimal(report["equity"]), "Saldo del fondo incorrecto.")
    remaining = sum((Fraction(s) for s in pool.lots.values_list("units", flat=True)), Fraction())
    require(remaining * Fraction(report["nav"]) == Fraction(pool.equity), "El valor de las unidades no cuadra.")

    entries = []
    def add(entry, wallet, value):
        require(entry and entry.wallet_id == wallet and entry.amount == value
                and entry.tx_type == WalletTransaction.TX_TRANSFER_IN and entry.initiated_by_id == reviewer.pk,
                "El abono no corresponde a la valoración firmada.")
        entries.append(entry)
    movements = pool.movements.filter(period=draft.number, cancelled=False)
    require(not movements.filter(settled=False).exists(), "Hay movimientos pendientes después de firmar.")
    for move in movements.filter(kind="rescate"):
        payout = Decimal(report["payouts"][str(move.pk)])
        if payout:
            add(move.entry, move.wallet_id, payout)
        else:
            require(move.entry_id is None, "Abono inesperado en un rescate de valor cero.")
    broker_fee = Decimal(report.get("broker_fee", 0))
    booked = BrokerLedger.objects.filter(revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE, meta__period=draft.pk)
    require(booked.count() == int(bool(broker_fee)), "Ingreso omitido o duplicado en el libro del broker.")
    if broker_fee:
        entry = draft.broker_fee_entry
        require(entry and entry.amount == broker_fee and entry.meta.get("period") == draft.pk, "Parte del broker incorrecta.")
    else:
        require(draft.broker_fee_entry_id is None, "Ingreso inesperado del broker.")
    fee = Decimal(report.get("master_fee", report["fee"]))
    if fee:
        add(draft.fee_entry, pool.master_id, fee)
    else:
        require(draft.fee_entry_id is None, "Abono inesperado de comisión.")
    prefix = f"Cierre PAMM {pool.pk}/{draft.number} · "
    ledger_ids = set(WalletTransaction.objects.filter(note__startswith=prefix).values_list("pk", flat=True))
    require(len(ledger_ids) == len(entries) and ledger_ids == {e.pk for e in entries}, "Abono omitido o duplicado.")
    deltas = Counter()
    for entry in entries:
        deltas[entry.wallet_id] += entry.amount
    require({w: v + deltas[w] for w, v in before[0].items()} == after[0], "Variación inesperada de una billetera.")
    require(before[2] == after[2], "Los registros del circuito externo cambiaron.")
    return entries


def run(args, state, profile):
    from django.contrib.auth import authenticate
    from pamm_wallet.services import approve, ops

    draft = select_draft(args.fund, args.period, args.revision)
    reviewer = authenticate(username=args.reviewer, password=profile["passwords"].get(args.reviewer))
    require(reviewer is not None and ops(reviewer) and reviewer.pk != draft.prepared_by_id,
            "Selecciona un revisor de pruebas autorizado y distinto de quien preparó el borrador.")
    if draft.approved_at is not None:
        print(f"Período {draft.number}, versión {draft.revision}, ya firmado por {draft.approved_by.username}.")
        return
    require(draft.number == draft.pool.next_period, "El borrador ya no pertenece al período abierto.")
    report = draft.statement
    pending_credits = sum(Decimal(v) > 0 for v in report["payouts"].values()) + (Decimal(report.get("master_fee", report["fee"])) > 0)
    directory = Path(tempfile.mkdtemp(prefix="interrupcion-", dir=state))
    backup(state, directory)
    print(f"{draft.pool.name}, período {draft.number}, versión {draft.revision}. Respaldo: {directory}", flush=True)
    original = snapshot()
    crash_after_writes(draft, reviewer, pending_credits)
    require(snapshot() == original, "El estado financiero cambió después de la interrupción. Revisa el respaldo.")
    print("Reversión comprobada: se conservaron las billeteras, el libro y el borrador con la primera firma.", flush=True)
    approve(draft.pool_id, reviewer, draft.number, revision=draft.revision)
    posted = snapshot()
    entries = verify_committed(draft, reviewer, original, posted)
    approve(draft.pool_id, reviewer, draft.number, revision=draft.revision)
    require(snapshot() == posted, "La repetición de una aprobación confirmada cambió el estado.")
    result = {
        "fondo": draft.pool.name, "periodo": draft.number, "version": draft.revision, "respaldo": str(directory),
        "preparo": draft.prepared_by.username, "segunda_firma": reviewer.username,
        "billeteras_conciliadas": len(posted[0]), "patrimonio_inicial": report["opening"],
        "patrimonio_bruto": report["gross"], "aporte": report["deposits"], "rescates": report["withdrawals"],
        "comision": report["fee"], "fondo_final": report["equity"],
        "abonos": [{"cuenta": e.wallet.user.username, "importe": str(e.amount),
                    "saldo_antes": str(original[0][e.wallet_id]), "saldo_final": str(posted[0][e.wallet_id])} for e in entries],
        "reversion_integra": True, "reenvio_sin_cambios": True, "circuito_externo_sin_cambios": True,
        "fecha_utc": datetime.now(timezone.utc).isoformat(),
    }
    evidence = json.dumps(result, ensure_ascii=False, indent=2)
    (directory / "resultado.json").write_text(evidence + "\n", encoding="utf-8")
    print(evidence, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True, help="Directorio privado de la instancia ficticia")
    parser.add_argument("--fund", help="Nombre del fondo (opcional si el borrador es único)")
    parser.add_argument("--period", type=int, help="Fija el período para reintentos entre ejecuciones")
    parser.add_argument("--revision", type=int, help="Fija también la versión del borrador")
    parser.add_argument("--reviewer", required=True, help="Cuenta de pruebas que da la segunda firma")
    args = parser.parse_args()
    os.umask(0o077)
    state = args.state.resolve()
    profile = configure(state)
    with (state / ".ensayo-interrupcion.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(args, state, profile)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        sys.exit(str(error))

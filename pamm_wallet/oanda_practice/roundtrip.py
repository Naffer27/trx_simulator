"""Execute or resume the minimum round trip. Both signatures happen separately in Ops."""
from decimal import Decimal
import fcntl
import json
from uuid import UUID

from .. import allocation, certification, master_orders, precision, practice_carry, services
from . import ADAPTER
from .client import SYMBOL, Trial, order_keys, require, write
from .statement import digest, get_statement
from .venue import active_trial, state_directory, statement_path


def run(pool, master, number, api):
    services.local_only()
    require(certification.adapter_path(pool) == ADAPTER and api.account == pool.execution_account and
            number > 0 and master.is_active and master.pk == pool.master.user_id, "Cuenta o master fuera del ensayo.")
    directory = state_directory(api.account)
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / "roundtrip.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        pool.refresh_from_db()
        path = statement_path(api.account, number)
        if path.exists():
            from .venue import PracticeVenue
            venue = PracticeVenue(api.account)
            venue.load(number)
            return venue.data
        require(pool.next_period == number and not pool.periods.filter(number=number).exists(),
                "El período ya se preparó o cerró.")
        journal = directory / f"orders-{number}.json"
        known = {key.hex for key in pool.instructions.filter(period=number).values_list("key", flat=True)}
        require(known <= set(order_keys(api.account, number).values()), "Hay órdenes ajenas al ensayo del período.")
        require(not known or journal.is_file(), "Hay órdenes previas pero falta su diario. Recupera el respaldo.")
        trial = Trial(api, journal, number)
        trial.prepare()
        if number > 1:
            previous = json.loads(statement_path(api.account, number - 1).read_text())
            require(previous["sha256"] == digest(previous["corte"]) and previous["corte"]["cuenta"] == api.account
                    and previous["period"] == number - 1 and previous["corte"]["hasta"] == trial.state["baseline"]
                    and Decimal(previous["corte"]["patrimonio"]) == Decimal(trial.state["balance"]),
                    "El saldo o la secuencia del proveedor cambió.")
        if practice_carry.prior_statement(pool, number) is not None:
            practice_carry.opening(pool, number, Decimal(trial.state["balance"]))
        elif pool.practiceopening_set.filter(number=number).exists():
            allocation.verified(pool, number, Decimal(trial.state["balance"]))
        else:
            precision.opening_for(pool, number, Decimal(trial.state["balance"]))
        context = active_trial.set(trial)
        try:
            fills = execute(pool, master, trial)
        finally:
            active_trial.reset(context)
        result = get_statement(api, fills, trial.state)
        require(result == get_statement(api, fills, trial.state), "El proveedor cambió las cifras del corte.")
        write(path, dict(period=number, corte=result, sha256=digest(result)))
        return result


def execute(pool, master, trial):
    tickets = {}
    for side, key in trial.keys.items():
        known = pool.instructions.filter(pk=UUID(key)).exists()
        row = master_orders.instruct(pool, master, trial.period, key, SYMBOL, side, trial.state["units"], retry=known)
        require(row.status == "filled", "Acuse pendiente. Reanuda el mismo período para consultar su referencia.")
        tickets[side] = row
    require(pool.instructions.filter(period=trial.period).count() == 2, "Hay otras instrucciones en el período.")
    receipt = {}
    for side, field in (("buy", "compra"), ("sell", "cierre")):
        row = tickets[side]
        event, trade_id = trial.find(row.key.hex)
        require(row.venue_id == event["orderID"] and row.filled == abs(Decimal(event["units"])), "Ejecución distinta del master.")
        if side == "buy":
            receipt["trade"] = trade_id
        require(receipt["trade"] == trade_id, "El cierre pertenece a otra operación.")
        receipt[field] = dict(orden=event["orderID"], ejecucion=event["id"], precio=event["price"], unidades=event["units"])
    final = trial.flat_account()["account"]
    receipt["saldo_final_usd"] = final["balance"]
    receipt["resultado_realizado_usd"] = str(Decimal(final["balance"]) - Decimal(trial.state["balance"]))
    return receipt

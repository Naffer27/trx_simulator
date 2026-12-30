"""Local rehearsal only. No provider credentials, network adapter or posting path."""
from decimal import Decimal as D
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.db import transaction
from django.utils import timezone

from simulator.pamm_execution import (PoolMarketOrder, VenueOrderReport, PammExecutionUnavailable,
                                      order_reports, real_opening_book)
from .models import FundPlan, OrderTicket
from .settlement import ROLES, calendar, canonical, fingerprint, gaps, limits, require, verify

SCENARIOS = {
    "ok": "Cierre y reintento",
    "partial": "Ejecución parcial y confirmación",
    "late": "Respuesta perdida y recuperación",
    "offline": "Desconexión antes de enviar",
    "rejected": "Orden rechazada",
    "unknown": "Confirmación pendiente",
    "cent": "Descuadre de un centavo",
    "gap": "Período ausente",
    "idle": "Corte sin actividad justificado",
    "amend": "Rectificación con historial",
}


class PaperVenue:
    """The only available counterparty. All keys and prices are fictitious."""
    def __init__(self, scenario):
        self.scenario = scenario
        self.sent = {}
        self.calls = 0

    def lookup_order(self, master, key):
        if self.scenario == "offline":
            raise ConnectionError
        if key in self.sent:
            return self.sent[key]
        return VenueOrderReport(key, None, "not_found", D(0), None)

    def submit_market_order(self, order):
        key = order.client_order_id
        self.calls += 1
        ref = "paper-" + key
        if self.scenario == "rejected":
            self.sent[key] = VenueOrderReport(key, ref, "rejected", D(0), None, D(0), D(0))
            return self.sent[key]
        if self.scenario == "unknown":
            self.sent[key] = VenueOrderReport(key, None, "unknown", D(0), None)
            raise TimeoutError
        units = order.quantity_units
        report = VenueOrderReport(key, ref, "filled", units, D("10"), D("101") if
                                  order.side == "sell" else D("0"), D("0.50"))
        self.sent[key] = report
        if self.scenario == "late":
            raise TimeoutError
        if self.scenario == "partial":
            return VenueOrderReport(key, ref, "partially_filled", units / 2, D(10))
        return report


@transaction.atomic
def reserve(plan, period, key, symbol, signed, reduce_only):
    plan = FundPlan.objects.select_for_update().get(pk=plan.pk)
    previous = OrderTicket.objects.filter(key=key).first()
    if previous:
        require((previous.plan_id, previous.period, previous.symbol, previous.signed_units,
                 previous.reduce_only) == (plan.pk, period, symbol, signed, reduce_only),
                "La referencia ya corresponde a otra instrucción.")
        return previous, False
    require(period >= plan.first_period and key.startswith("test-") and len(key) <= 54, "Referencia de ensayo incorrecta.")
    limits(plan, symbol, abs(signed))
    if not reduce_only:
        real_opening_book(plan.book)
        require(not FundPlan.objects.filter(fund=plan.fund, revision__gt=plan.revision).exists(),
                "Usa la revisión más reciente.")
    tickets = OrderTicket.objects.filter(plan=plan, period=period, symbol=symbol,
                                         key__startswith=key.rsplit("-", 1)[0] + "-")
    require(not tickets.exclude(state__in=("filled", "cancelled", "rejected")).exists(),
            "Consulta primero la instrucción sin confirmar.")
    position = sum((x.filled if x.signed_units > 0 else -x.filled) for x in tickets)
    if reduce_only:
        require(position * signed < 0 and abs(signed) <= abs(position), "El cierre aumentaría la exposición.")
    else:
        require(position == 0, "Ya hay una apertura en el ensayo.")
    return OrderTicket.objects.create(plan=plan, key=key, symbol=symbol, period=period, signed_units=signed,
                                      reduce_only=reduce_only, state="reserved"), True


def dispatch(venue, plan, period, key, symbol, signed, *, reduce_only=False):
    require(type(venue) is PaperVenue, "Solo se permite la contraparte ficticia.")
    ticket, new = reserve(plan, period, key, symbol, signed, reduce_only)
    order = PoolMarketOrder(plan.master, key, symbol, "buy" if signed > 0 else "sell", abs(signed))
    if ticket.state in ("filled", "cancelled", "rejected"):
        return ticket, None
    try:
        # The reservation survives an interrupted attempt. Every retry only looks up the same ID.
        if new and not reduce_only:
            real_opening_book(plan.book)
        observations = list(order_reports(venue, order, allow_submit=new))
    except (TimeoutError, ConnectionError, PammExecutionUnavailable):
        observations = []
    report = observations[-1] if observations else None
    with transaction.atomic():
        row = OrderTicket.objects.select_for_update().get(pk=ticket.pk)
        if row.state in ("filled", "cancelled", "rejected"):
            return row, None
        if report is None or report.status in ("not_found", "unknown"):
            row.state = "unknown"
        else:
            require(report.filled_units >= row.filled and
                    (not row.external_ref or row.external_ref == report.venue_order_id),
                    "El informe contradice una ejecución anterior.")
            row.state = report.status
            row.filled = report.filled_units
            row.external_ref = report.venue_order_id or ""
        row.save(update_fields=["state", "filled", "external_ref", "updated_at"])
        return row, report


def sample(plan, scenario):
    """Exercise the full report validator with ephemeral signers. Never call accept()."""
    require(scenario in SCENARIOS, "Selecciona un escenario.")
    if scenario == "gap":
        first = plan.first_period
        missing = gaps([first, first + 2])
        return {"ok": False, "result": f"Falta el período {missing[0][0]}. Se excluyen importes."}
    if plan.first_cut > timezone.now():
        return {"ok": False, "result": "El primer corte aún no vence. Usa una fecha pasada para ensayar."}
    venue = PaperVenue(scenario)
    batch = "test-" + uuid4().hex
    symbol = next(iter(plan.instruments))
    instrument = plan.instruments[symbol]
    orders = []
    idle = scenario == "idle"
    for side in (() if idle else ("buy", "sell")):
        key = batch + "-" + side
        units = D(instrument["min"])
        signed = units if side == "buy" else -units
        args = venue, plan, plan.first_period, key, symbol, signed
        row, report = dispatch(*args, reduce_only=side == "sell")
        dispatch(*args, reduce_only=side == "sell")
        if row.state != "filled":
            return {"ok": False, "result": "Orden rechazada. Cierre detenido." if row.state == "rejected"
                    else "Sin confirmación. Cierre detenido y sin reenvío.", "sent": venue.calls}
        orders.append(dict(id=key, ref=row.external_ref, symbol=symbol, state=row.state, side=side,
                           book="A", units=str(units), contract=instrument["contract"], account=plan.master,
                           cash=int(report.cash_delta_before_cost_usd * 100), cost=int(report.cost_usd * 100)))
    require(venue.calls == len(orders), "Se detectó un envío repetido.")
    doc = statement(plan, orders, idle=idle)
    if scenario == "cent":
        doc["closing"] += 1
        doc["available"] += 1
    private = {k: Ed25519PrivateKey.generate() for k in ROLES}
    public = {k: signer.public_key().public_bytes_raw() for k, signer in private.items()}

    def check():
        signatures = {k: signer.sign(canonical(doc)).hex() for k, signer in private.items()}
        return verify(plan, doc, signatures, public, rehearsal=True)
    try:
        check()
    except ValueError as exc:
        return {"ok": False, "result": str(exc)}
    original = fingerprint(doc)
    if scenario == "amend":
        doc.update(reason="Rectificación de reparto en ensayo", receipt="revision-" + uuid4().hex,
                   supersedes=original, broker_cents=600, manager_cents=1400)
        check()
    return {"ok": True, "result": "Corte sin actividad justificado." if idle else
            "Cuadre al centavo. Ningún envío duplicado.", "sent": venue.calls, "original": original,
            "receipt": fingerprint(doc), "broker": doc["broker_cents"], "manager": doc["manager_cents"],
            "net": doc["net_cents"]}


def statement(plan, orders, *, idle=False):
    amount = 0 if idle else 10000
    return dict(fund=plan.fund, scope="REHEARSAL", currency="USD", book="A", master=plan.master,
                revision=plan.revision, configuration=fingerprint([calendar(plan), plan.instruments]),
                period=plan.first_period, cutoff=plan.first_cut.isoformat(), approved_at=timezone.now().isoformat(),
                approved=True, complete=True, flat=True, receipt="test-" + uuid4().hex,
                close_id="test-" + uuid4().hex, opening=100000, closing=100000 + amount, held=0,
                available=100000 + amount, gross_cents=amount, broker_cents=amount // 20,
                manager_cents=3 * amount // 20, fee_cents=amount // 5, net_cents=amount * 4 // 5,
                orders=orders, idle_reason="Sin actividad según el extracto de ensayo" if idle else "")

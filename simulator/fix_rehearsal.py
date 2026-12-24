"""One fictional spot order per isolated FIX 4.4 session, never a trading route."""
from decimal import Decimal as D
from uuid import uuid4

from .fix44 import Loopback, ProtocolError, require, timestamp

SCENARIOS = {
    "full": "Ejecución completa", "partial": "Ejecución parcial y cancelación",
    "reject": "Rechazo", "recover": "Corte y recuperación del informe",
    "duplicate": "Confirmación duplicada", "offline": "Corte sin confirmación",
}
LABELS = {"A": "Logon", "5": "Logout", "0": "Heartbeat", "1": "TestRequest", "2": "ResendRequest",
          "4": "SequenceReset", "V": "MarketDataRequest", "W": "MarketDataSnapshotFullRefresh",
          "D": "NewOrderSingle", "8": "ExecutionReport", "F": "OrderCancelRequest"}
STATES = {"0": "Aceptada", "1": "Parcial", "2": "Ejecutada", "4": "Parcial y cancelada",
          "8": "Rechazada", "?": "Sin confirmar"}


def fmt(n):
    return format(n, "f")


def number(value):
    require(isinstance(value, str) and len(value) <= 40 and value.replace(".", "", 1).isdigit()
            and value.isascii(), "Cantidad FIX no válida")
    return D(value)


def snapshot(link, symbol, bid, ask):
    request = [(262, "MD1"), (263, "0"), (264, 1), (267, 2), (269, 0), (269, 1), (146, 1), (55, symbol)]
    req = link.exchange(link.client, "V", request)
    require(req.fields == tuple((k, str(v)) for k, v in request), "Solicitud de precios incorrecta")
    msg = link.exchange(link.venue, "W", [(262, "MD1"), (55, symbol), (268, 2),
                                         (269, 0), (270, fmt(bid)), (269, 1), (270, fmt(ask))])
    require([tag for tag, _ in msg.fields] == [262, 55, 268, 269, 270, 269, 270], "Falta precio")
    ref, instrument, count, left, b, right, a = (v for _, v in msg.fields)
    require((ref, instrument, count, left, right) == ("MD1", symbol, "2", "0", "1")
            and 0 < number(b) <= number(a), "Cotización incompatible")
    return number(b), number(a)


class Order:
    """Client-side cumulative quantities. A repeated ExecID never creates a second fill."""
    def __init__(self, key, symbol, side, units, price):
        self.key, self.symbol, self.side = key, symbol, side
        self.units, self.price = units, price
        self.state, self.cum, self.venue_id = "?", D(0), None
        self.executions = {}

    def apply(self, msg):
        require(msg.kind == "8", "Falta informe de ejecución")
        f = msg.values(37, 11, 17, 150, 39, 55, 54, 38, 151, 14, 6)
        if f[17] in self.executions:
            require(f == self.executions[f[17]], "Conflicto en ExecID")
            return False
        kind, status = f[150], f[39]
        require((kind, status) in {("0","0"), ("F","1"), ("F","2"), ("4","4"), ("8","8")},
                "Tipo de informe no admitido")
        require(status in {"?":"08", "0":"12", "1":"124"}.get(self.state, ""), "Transición inválida")
        if status == "4":
            require(f.get(41) == self.key and f[11] == self.key+"-C", "Cancelación ajena")
        else:
            require(f[11] == self.key, "Referencia de otra orden")
        require(f[55] == self.symbol and f[54] == self.side and number(f[38]) == self.units
                and (self.venue_id is None or self.venue_id == f[37]), "Orden incompatible")
        cum, leaves, average = number(f[14]), number(f[151]), number(f[6])
        require(self.cum <= cum <= self.units and leaves == (0 if status in "48" else self.units-cum),
                "Cantidades incompatibles")
        if kind == "F":
            require(positive_fill(f, cum-self.cum, self.price) and (status == "2") == (cum == self.units),
                    "Ejecución incompatible")
        else:
            require(cum == self.cum and number(f.get(32, "0")) == 0, "Volumen inesperado")
        require(average == (self.price if cum else 0), "Precio medio incorrecto")
        self.cum, self.state, self.venue_id = cum, status, f[37]
        self.executions[f[17]] = f
        return True


def positive_fill(tags, delta, price):
    return delta > 0 and number(tags.get(32, "0")) == delta and number(tags.get(31, "0")) == price


class FictionalVenue:
    def __init__(self, symbol, bid, ask):
        self.symbol, self.bid, self.ask = symbol, bid, ask
        self.key, self.filled, self.count = None, D(0), 0

    def accept(self, msg):
        require(msg.kind == "D" and self.key is None, "Orden duplicada o inválida")
        f = msg.values(11, 55, 54, 60, 38, 40)
        require(f[55] == self.symbol and f[54] in ("1", "2") and f[40] == "1"
                and number(f[38]) > 0, "Orden fuera del perfil")
        self.key, self.side, self.units = f[11], f[54], number(f[38])
        self.price = self.ask if self.side == "1" else self.bid

    def report(self, status, cum, cancel=None):
        order_id = self.key
        extra = []
        if status == "4":
            require(cancel is not None and cancel.kind == "F", "Cancelación inválida")
            c = cancel.values(41, 11, 55, 54, 60, 38)
            require(c[41] == self.key and c[11] == self.key+"-C" and number(c[38]) == self.units
                    and c[55] == self.symbol and c[54] == self.side, "Cancelación incompatible")
            order_id = c[11]
            extra = [(41, self.key)]
        self.count += 1
        kind = "F" if status in ("1", "2") else status
        fields = [(37, "LP-"+self.key), (11, order_id)] + extra + [
            (17, f"TEST-{self.count}"), (150, kind), (39, status), (55, self.symbol),
            (54, self.side), (38, fmt(self.units))]
        if kind == "F":
            fields += [(32, fmt(cum-self.filled)), (31, fmt(self.price))]
        fields += [(151, fmt(D(0) if status in "48" else self.units-cum)), (14, fmt(cum)),
                   (6, fmt(self.price if cum else D(0))), (60, timestamp())]
        self.filled = cum
        return fields


def run(*, symbol, side, lots, contract, bid, ask, scenario, partial=None):
    """Quantities on the simulated wire are units. Partial remainders never resubmit."""
    require(scenario in SCENARIOS and side in ("BUY", "SELL") and lots > 0 and contract > 0, "Ensayo inválido")
    require((0 < partial < lots if partial is not None else False) if scenario == "partial"
            else partial is None, "Volumen parcial inválido")
    link = Loopback()
    link.login()
    bid, ask = snapshot(link, symbol, bid, ask)
    venue = FictionalVenue(symbol, bid, ask)
    key = uuid4().hex
    units, direction = lots*contract, "1" if side == "BUY" else "2"
    order = Order(key, symbol, direction, units, ask if direction == "1" else bid)
    details = [(55, symbol), (54, direction), (60, timestamp()), (38, fmt(units))]
    venue.accept(link.exchange(link.client, "D", [(11, key)] + details + [(40, "1")]))
    duplicates = 0
    if scenario == "offline":
        link.disconnect()
    elif scenario == "reject":
        order.apply(link.exchange(link.venue, "8", venue.report("8", D(0))))
    else:
        order.apply(link.exchange(link.venue, "8", venue.report("0", D(0))))
        if scenario == "partial":
            order.apply(link.exchange(link.venue, "8", venue.report("1", partial*contract)))
            cancel = link.exchange(link.client, "F", [(41, key), (11, key+"-C")] + details)
            order.apply(link.exchange(link.venue, "8", venue.report("4", venue.filled, cancel)))
        else:
            fill = venue.report("2", units)
            if scenario == "recover":
                link.exchange(link.venue, "8", fill, drop=True)
                link.disconnect()
                link.login()
                require(len(link.recovered) == 1 and link.recovered[0].replay, "Falta confirmación recuperada")
                order.apply(link.recovered[0])
            else:
                order.apply(link.exchange(link.venue, "8", fill))
                if scenario == "duplicate":
                    duplicates = int(not order.apply(link.exchange(link.venue, "8", fill)))
    confirmed = order.state in ("2", "4", "8")
    if confirmed:
        require(order.cum == venue.filled and order.units == venue.units, "Diferencia con la contraparte ficticia")
        link.logout()
    return dict(symbol=symbol, scenario=scenario, status=STATES[order.state], confirmed=confirmed,
                filled=order.cum/contract, remaining=lots-order.cum/contract, price=order.price,
                units=units, bid=bid, ask=ask, duplicates=duplicates, recovered=len(link.recovered),
                gaps=link.gaps, messages=len(link.trace), order_id=key,
                trace=[(s, n, k, LABELS[k], state) for s,n,k,state in link.trace])

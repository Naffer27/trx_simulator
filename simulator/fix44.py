"""Closed FIX 4.4 rehearsal profile. No hosts, account credentials or live transport.

One exercise owns both endpoints. Keep sequence numbers, original sending times
and message journals through a broken link, never across separate exercises.
"""
from dataclasses import dataclass
from datetime import datetime, timezone

SOH = b"\x01"
BEGIN = b"8=FIX.4.4\x019="
LIMIT = 8192
ADMIN = frozenset("A50124")
TYPES = ADMIN | frozenset("VWDF8")


class ProtocolError(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise ProtocolError(message)


def timestamp():
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H:%M:%S.%f")[:-3]


def encode(fields):
    parts = []
    for tag, value in fields:
        v = str(value)
        require(type(tag) is int and 0 < tag < 10000 and tag not in (8, 9, 10)
                and v.isascii() and v.isprintable() and 0 < len(v) <= 128, "Campo FIX no válido")
        parts.append(f"{tag}={v}".encode("ascii") + SOH)
    body = b"".join(parts)
    require(0 < len(body) <= LIMIT, "Longitud FIX no válida")
    raw = BEGIN + str(len(body)).encode() + SOH + body
    return raw + b"10=%03d\x01" % (sum(raw) % 256)


class Stream:
    """Decode partial/coalesced frames, preserving group order and repeated tags."""
    def __init__(self):
        self.buffer = b""

    def feed(self, data):
        self.buffer += data
        frames = []
        while self.buffer:
            raw = self.buffer
            require(raw[:len(BEGIN)] == BEGIN[:len(raw)], "Versión FIX no admitida")
            split = raw.find(SOH, len(BEGIN))
            if split < 0:
                require(len(raw) <= len(BEGIN) + 4, "Falta BodyLength")
                break
            size = raw[len(BEGIN):split]
            require(0 < len(size) <= 4 and size.isdigit() and 0 < int(size) <= LIMIT, "BodyLength inválido")
            end = split + 1 + int(size)
            if len(raw) < end + 7:
                break
            require(raw[end-1:end] == SOH and raw[end:end+7] == b"10=%03d\x01" % (sum(raw[:end]) % 256),
                    "Longitud o suma de control incorrecta")
            fields = []
            for part in raw[split+1:end-1].split(SOH):
                tag, _, value = part.partition(b"=")
                require(0 < len(tag) <= 4 and tag.isdigit() and int(tag) not in (0, 8, 9, 10)
                        and 0 < len(value) <= 128 and all(32 <= b <= 126 for b in value), "Campo FIX mal formado")
                fields.append((int(tag), value.decode("ascii")))
            frames.append(tuple(fields))
            self.buffer = raw[end+7:]
        return frames


def integer(value):
    require(value.isascii() and value.isdigit() and 0 < len(value) <= 9 and int(value) > 0, "Secuencia inválida")
    return int(value)


@dataclass(frozen=True)
class Message:
    kind: str
    number: int
    fields: tuple
    replay: bool = False

    def values(self, *required):
        result = dict(self.fields)
        require(len(result) == len(self.fields) and all(k in result for k in required), "Campos repetidos o ausentes")
        return result


class Session:
    def __init__(self, sender, target):
        self.sender, self.target = sender, target
        self.next_out = self.next_in = 1
        self.journal = {}
        self.received = {}
        self.connected = False
        self.reader = Stream()

    def disconnect(self):
        self.connected = False
        self.reader = Stream()

    def _wire(self, kind, seq, fields, sent, original=None):
        header = [(35, kind), (49, self.sender), (56, self.target), (34, seq)]
        if original:
            header += [(43, "Y"), (52, sent), (122, original)]
        else:
            header += [(52, sent)]
        return encode(header + list(fields))

    def send(self, kind, fields=()):
        require(kind in TYPES and (self.connected or kind in ("A", "2")), "Sesión sin iniciar")
        require(kind != "A" or not self.connected, "Logon repetido")
        require(self.next_out <= 128, "Límite del ensayo")
        now = timestamp()
        fields = tuple(fields)
        raw = self._wire(kind, self.next_out, fields, now)
        self.journal[self.next_out] = (kind, fields, now)
        self.next_out += 1
        return raw

    def resend(self, request):
        require(request.kind == "2", "Se esperaba ResendRequest")
        tags = request.values(7, 16)
        first = integer(tags[7])
        last = self.next_out - 1 if tags[16] == "0" else integer(tags[16])
        require(first <= last < self.next_out, "Rango de reenvío inválido")
        for seq in range(first, last + 1):
            kind, fields, original = self.journal[seq]
            if kind in ADMIN:
                kind, fields = "4", [(123, "Y"), (36, seq + 1)]
            yield self._wire(kind, seq, fields, timestamp(), original)

    def accept(self, packet):
        """Do not process a message above the expected sequence until the gap is filled."""
        require([k for k, _ in packet[:4]] == [35, 49, 56, 34] and len(packet) >= 5, "Cabecera FIX inválida")
        (kind, sender, target, number) = (v for _, v in packet[:4])
        require(target == self.sender and sender == self.target and kind in TYPES, "Sesión o mensaje incorrecto")
        seq = integer(number)
        replay = packet[4][0] == 43
        pos = 7 if replay else 5
        if replay:
            require(packet[4] == (43, "Y") and [k for k, _ in packet[5:7]] == [52, 122]
                    and packet[6][1] <= packet[5][1], "Reenvío inválido")
        else:
            require(packet[4][0] == 52, "Falta SendingTime")
        require(not any(k in (35, 49, 56, 34, 52, 43, 122) for k, _ in packet[pos:]), "Cabecera duplicada")
        msg = Message(kind, seq, packet[pos:], replay)
        key = (kind, msg.fields, packet[pos-1][1])
        if seq < self.next_in:
            require(replay and self.received.get(seq) == key, "Secuencia repetida o alterada")
            return None
        require(seq == self.next_in, "Hueco de secuencia sin recuperar")
        require(self.connected or kind in ("A", "2") or replay, "Sesión sin iniciar")
        if kind == "A":
            f = msg.values(98, 108)
            require(not self.connected and not replay and f[98] == "0" and f[108] == "30", "Logon rechazado")
            self.connected = True
        elif kind == "4":
            f = msg.values(123, 36)
            require(replay and f[123] == "Y" and integer(f[36]) == seq+1, "Salto de secuencia no permitido")
        elif kind == "5":
            self.connected = False
        self.received[seq] = key
        self.next_in += 1
        return msg


class Loopback:
    """Two endpoints exchange actual encoded frames. The only peer lives in this object."""
    def __init__(self):
        self.client = Session("MB_DEMO", "LP_TEST")
        self.venue = Session("LP_TEST", "MB_DEMO")
        self.trace = []
        self.recovered = []
        self.gaps = 0

    def deliver(self, source, wire, *, drop=False):
        peer = self.venue if source is self.client else self.client
        frame = peer.reader.feed(wire[:7]) + peer.reader.feed(wire[7:])
        require(len(frame) == 1 and not peer.reader.buffer, "Trama incompleta")
        packet = frame[0]
        seq = integer(packet[3][1])
        self.trace.append((source.sender, seq, packet[0][1], "Interrumpido" if drop else
                           "Reenvío" if packet[4][0] == 43 else "Recibido"))
        if drop:
            return None
        if seq > peer.next_in:
            self.gaps += 1
            req = self.exchange(peer, "2", [(7, peer.next_in), (16, seq-1)])
            for replay in source.resend(req):
                recovered = self.deliver(source, replay)
                if recovered and recovered.kind not in ADMIN:
                    self.recovered.append(recovered)
        return peer.accept(packet)

    def exchange(self, source, kind, fields=(), **kwargs):
        return self.deliver(source, source.send(kind, fields), **kwargs)

    def login(self):
        fields = [(98, 0), (108, 30)]
        hello = self.client.send("A", fields)
        response = self.venue.send("A", fields)
        self.deliver(self.client, hello)
        self.deliver(self.venue, response)
        token = self.exchange(self.client, "1", [(112, "TEST")]).values(112)[112]
        pong = self.exchange(self.venue, "0", [(112, token)])
        require(pong.values(112)[112] == "TEST", "Heartbeat incorrecto")

    def disconnect(self):
        self.client.disconnect()
        self.venue.disconnect()

    def logout(self):
        goodbye = self.client.send("5")
        response = self.venue.send("5")
        self.deliver(self.client, goodbye)
        self.deliver(self.venue, response)

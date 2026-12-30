"""Local Nginx aggregate collector. No network client, database or customer events."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import select
import socket
import time

TARGET = Path("/run/money-ddos/summary.json")
# Only fixed labels from the Nginx maps. Reject any unexpected content.
MESSAGE = re.compile(
    rb"mb40: v1 (money|charts) (web|auth|api|ws|payments|pamm|static) "
    rb"([0-9]{3}) ([0-9]{1,9})[.]([0-9]{3}) ([01]) ([01]) ([01])$"
)


class Window:
    def __init__(self):
        self.minutes = {}
        self.started = int(time.time())
        self.last = None

    def record(self, message, now):
        match = MESSAGE.search(message)
        if not match:
            return False
        site, area, code, seconds, millis, rate, conns, edge = match.groups()
        counts = self.minutes.setdefault(int(now)//60, Counter())
        counts['total'] += 1
        counts[site.decode('ascii')] += 1
        counts[area.decode('ascii')] += 1
        if edge == b'1':
            counts[site.decode('ascii') + '_edge'] += 1
        if code == b'429':
            counts['limited'] += 1
        if code.startswith(b'5'):
            counts['errors'] += 1
        if code == b'499':
            counts['cancelled'] += 1
        if code == b'101':
            counts['upgrades'] += 1
        if rate == b'1' or conns == b'1':
            counts['observe'] += 1
        if area != b'ws' and int(seconds) >= 2:
            counts['slow'] += 1
        self.last = int(now)
        return True

    def snapshot(self, now):
        minute = int(now)//60
        self.minutes = {k:v for k,v in self.minutes.items() if 0 <= minute-k < 15}
        return dict(schema=1, updated=int(now), started=self.started, last=self.last,
                    minutes=self.minutes)

    def publish(self, target, now):
        tmp = target.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.snapshot(now), separators=(',', ':')))
        os.chmod(tmp, 0o640)
        os.replace(tmp, target)


def run(sock, path):
    sock.setblocking(False)
    window = Window()
    deadline = time.monotonic()
    while True:
        if time.monotonic() >= deadline:
            window.publish(path, time.time())
            deadline = time.monotonic() + 5
        if select.select([sock], [], [], max(0, deadline-time.monotonic()))[0]:
            for _ in range(1024):
                try:
                    packet = sock.recv(512)
                except BlockingIOError:
                    break
                window.record(packet, time.time())


if __name__ == "__main__":
    if os.environ.get('LISTEN_PID') != str(os.getpid()) or os.environ.get('LISTEN_FDS') != '1':
        raise SystemExit('Use the local systemd socket.')
    listener = socket.socket(fileno=3)
    if listener.family != socket.AF_UNIX or listener.type != socket.SOCK_DGRAM:
        raise SystemExit('Expected local datagrams.')
    run(listener, TARGET)

"""Point 43. A sealed two-cluster PostgreSQL 16 rehearsal. Never opens an existing database."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time

STATE = Path("/var/lib/money-disaster")
PORT = "55439"
STEPS = ("base", "archive", "fence", "restore", "documents", "ledger", "replay", "health")
# Amounts in cents. These are fixtures, never platform prices or commercial terms.
EVENTS = (
    ("in", "Luma", "client", 100000), ("fund", "client", "PAMM", 30000),
    ("pnl", "market", "PAMM", 3000), ("fee", "PAMM", "manager", 600),
    ("cost", "PAMM", "broker", 120), ("out", "client", "Luma", 6500),
)
BALANCES = {"Luma": -93500, "client": 63500, "PAMM": 32280, "market": -3000,
            "manager": 600, "broker": 120}


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def directions(events):
    result = {}
    for _, source, target, amount in events:
        for name, debit in ((source, -amount), (target, amount)):
            result[name] = result.get(name, 0) + debit
    return result


def check_files(directory, expected):
    actual = {}
    for item in directory.iterdir():
        require(item.is_file() and not item.is_symlink(), "Document type")
        actual[item.name] = hashlib.sha256(item.read_bytes()).hexdigest()
    require(actual == expected and len(actual) == 3, "Document integrity")


def validate(events, balances, positions, payments):
    require(tuple(sorted(events)) == tuple(sorted(EVENTS)), "Missing or duplicate movement")
    require(balances == directions(events) == BALANCES, "Money does not balance")
    require(positions == [("order-43", "EURUSD", 25)], "Position mismatch")
    require(payments == [("in", 100000), ("out", -6500)], "Payment mismatch")


def allowed_to_open(checks):
    # This is an assertion about the fixture only. There is no production switch.
    return all(checks.get(k) is True for k in STEPS)


class Sandbox:
    def __init__(self, root):
        self.root = root
        self.bin = next(p for p in (Path("/usr/lib/postgresql/16/bin"),
                                     Path("/opt/homebrew/opt/postgresql@16/bin"))
                        if (p/"pg_verifybackup").is_file())
        self.env = dict(PATH=f"{self.bin}:/usr/bin:/bin", HOME=str(root), TMPDIR=str(root),
                        LC_ALL="C", PGCONNECT_TIMEOUT="4", TZ="UTC")
        self.active = None
        self.checks = {}

    def run(self, name, *args, timeout=55, check=True):
        return subprocess.run([self.bin/name, *args], check=check, timeout=timeout,
                              cwd=self.root, env=self.env, text=True, capture_output=True,
                              stdin=subprocess.DEVNULL)

    def sql(self, statement):
        require(self.active is not None, "Cluster offline")
        return self.run("psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                        "-h", self.root, "-U", "mb_exercise", "-p", PORT,
                        "-d", "postgres", "-c", statement).stdout.strip()

    def start(self, name):
        require(self.active is None and name in ("source", "target"), "Writer still running")
        path = self.root/name
        self.active = path
        opts = (f"-c listen_addresses='' -k {self.root} -p {PORT} -c shared_buffers=16MB "
                "-c max_connections=12 -c max_wal_senders=3 -c wal_level=replica "
                "-c archive_mode=" + ("on" if name == "source" else "off"))
        self.run("pg_ctl", "-D", path, "-l", self.root/(name+".log"), "-w", "-t", "35", "-o", opts, "start")
        require(self.sql("SELECT current_setting('data_directory') WHERE inet_server_addr() IS NULL")
                == str(path), "Unexpected database")
        # A hot standby may already accept read-only queries while replay is in progress.
        self.wait_for_writer()

    def wait_for_writer(self):
        deadline = time.monotonic() + 30
        while self.sql("SELECT pg_is_in_recovery()") != "f":
            require(time.monotonic() < deadline, "Still recovering")
            time.sleep(.15)
        require(self.sql("SHOW transaction_read_only") == "off", "Still read-only")

    def stop(self):
        if self.active is None:
            return
        if (self.active/"postmaster.pid").exists():
            self.run("pg_ctl", "-D", self.active, "-w", "-m", "fast", "-t", "30", "stop")
        require(self.run("pg_ctl", "-D", self.active, "status", check=False).returncode == 3
                and not (self.root/(".s.PGSQL."+PORT)).exists(), "Stop not confirmed")
        self.active = None

    def reconcile(self):
        def rows(q):
            return [tuple(json.loads(r)) for r in self.sql(q).splitlines()]
        events = rows("SELECT json_build_array(ref,src,dst,cents) FROM movements")
        balances = dict(rows("SELECT json_build_array(account,cents) FROM balances"))
        positions = rows("SELECT json_build_array(ref,symbol,units) FROM positions")
        payments = rows("SELECT json_build_array(ref,cents) FROM receipts ORDER BY ref")
        validate(events, balances, positions, payments)

    def drill(self):
        r = self.root
        wal = r/"wal"
        wal.mkdir()
        docs = r/"documents"
        docs.mkdir()
        self.run("initdb", "-D", r/"source", "-U", "mb_exercise", "--locale=C", "-E", "UTF8",
                 "--auth-local=trust", "--auth-host=reject", "--no-sync", "--wal-segsize=4")
        with (r/"source/postgresql.conf").open("a") as f:
            f.write(f"\narchive_command = 'test ! -f {wal}/%f && cp %p {wal}/%f.tmp && mv {wal}/%f.tmp {wal}/%f'\n")
        self.start("source")
        self.sql("""CREATE TABLE movements(ref text primary key,src text,dst text,cents bigint);
            CREATE TABLE positions(ref text primary key,symbol text,units int);
            CREATE TABLE balances(account text primary key,cents bigint);
            CREATE TABLE receipts(ref text primary key,cents bigint);
            CREATE TABLE files(name text primary key,digest text);
            CREATE TABLE mark(id text primary key);
            INSERT INTO movements VALUES ('in','Luma','client',100000);
            INSERT INTO receipts VALUES ('in',100000);""")
        self.run("pg_basebackup", "-h", r, "-p", PORT, "-U", "mb_exercise", "-w",
                 "-D", r/"base", "-X", "stream", "-c", "fast")
        self.run("pg_verifybackup", r/"base")
        self.checks["base"] = True
        # These events exist only in the WAL following the verified base.
        statements = []
        for n in ("receipt", "order", "statement"):
            content = secrets.token_bytes(48)
            (docs/n).write_bytes(content)
            statements.append(f"INSERT INTO files VALUES ('{n}','{hashlib.sha256(content).hexdigest()}')")
        for ref, src, dst, cents in EVENTS[1:]:
            statements.append(f"INSERT INTO movements VALUES ('{ref}','{src}','{dst}',{cents})")
        for account, cents in BALANCES.items():
            statements.append(f"INSERT INTO balances VALUES ('{account}',{cents})")
        self.sql(";".join(statements) + """;INSERT INTO positions VALUES ('order-43','EURUSD',25);
            INSERT INTO receipts VALUES ('out',-6500); INSERT INTO mark VALUES ('last-good');""")
        self.reconcile()
        target = "mb43_" + secrets.token_hex(8)
        cut = time.monotonic()
        segment = self.sql(f"SELECT pg_walfile_name(pg_create_restore_point('{target}'))")
        self.sql("INSERT INTO mark VALUES ('too-late'); UPDATE balances SET cents=0 WHERE account='client'")
        self.sql("SELECT pg_switch_wal()")
        for _ in range(160):
            if (wal/segment).is_file():
                break
            time.sleep(.1)
        require((wal/segment).is_file(), "Missing recovery log")
        self.checks["archive"] = True
        incident = time.monotonic()
        self.stop()
        self.checks["fence"] = True
        dest = r/"target"
        shutil.copytree(r/"base", dest)
        self.run("pg_verifybackup", dest)
        (dest/"recovery.signal").touch()
        with (dest/"postgresql.auto.conf").open("a") as f:
            f.write(f"\nrestore_command = 'cp {wal}/%f %p'\nrecovery_target_name = '{target}'\n"
                    "recovery_target_action = 'promote'\n")
        self.start("target")
        require(self.sql("SELECT id FROM mark") == "last-good", "Wrong recovery point")
        self.checks["restore"] = True
        expected = dict(row.split("|") for row in self.sql("SELECT name,digest FROM files").splitlines())
        check_files(shutil.copytree(docs, r/"recovered-documents"), expected)
        self.checks["documents"] = True
        self.reconcile()
        self.checks["ledger"] = True
        self.sql("""INSERT INTO movements VALUES ('out','client','Luma',6500) ON CONFLICT DO NOTHING;
                    INSERT INTO positions VALUES ('order-43','EURUSD',25) ON CONFLICT DO NOTHING;
                    INSERT INTO receipts VALUES ('out',-6500) ON CONFLICT DO NOTHING""")
        self.reconcile()
        self.checks["replay"] = True
        require(self.sql("SELECT 1 WHERE NOT pg_is_in_recovery()") == "1", "Health check")
        self.checks["health"] = True
        require(allowed_to_open(self.checks), "Incomplete rehearsal")
        return dict(rto=math.ceil(time.monotonic()-incident), rpo=math.ceil(incident-cut))


def exercise(checks):
    require(os.geteuid() != 0, "Unprivileged rehearsal only")
    require(shutil.disk_usage("/tmp").free > 512*1024**2, "Insufficient scratch space")
    root = Path(tempfile.mkdtemp(dir="/tmp", prefix="mb43-")).resolve()
    lab = Sandbox(root)
    lab.checks = checks
    try:
        return lab.drill()
    finally:
        # Keep scratch if the process cannot be confirmed stopped.
        lab.stop()
        shutil.rmtree(root)


def publish(row):
    state = STATE/"last.json"
    with tempfile.NamedTemporaryFile(dir=STATE, mode="w", delete=False) as f:
        json.dump(row, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, state)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("action", choices=["exercise", "scheduled"])
    args = parser.parse_args()
    scheduled = args.action == "scheduled"
    if scheduled:
        require(os.environ.get("STATE_DIRECTORY") == str(STATE), "Missing state directory")
    row = dict(version=1, ok=False, checks={}, at=datetime.now(timezone.utc).isoformat())
    if scheduled:
        publish(row)
    try:
        row.update(exercise(row["checks"]))
        row["ok"] = True
    finally:
        row["at"] = datetime.now(timezone.utc).isoformat()
        if scheduled:
            publish(row)
    print(json.dumps(row))


if __name__ == "__main__":
    main()

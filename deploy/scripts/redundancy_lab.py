"""Money 39: isolated PostgreSQL 16 physical replication drill.

No Django, dotenv, live data, existing cluster, TCP listener or operator-supplied
connection target. The synthetic journal is a lab fixture, not a trading route.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time


class LabError(Exception):
    pass


class WriterActive(LabError):
    pass


class ReplicaNotReady(LabError):
    pass


def require(ok, message):
    if not ok:
        raise LabError(message)


def wait_for(predicate, label, seconds=20):
    deadline = time.monotonic() + seconds
    while not predicate():
        require(time.monotonic() < deadline, "Tiempo agotado: " + label)
        time.sleep(0.1)


def pg16():
    for directory in ("/usr/lib/postgresql/16/bin", "/opt/homebrew/opt/postgresql@16/bin",
                      "/usr/local/opt/postgresql@16/bin"):
        path = Path(directory)
        if all((path / exe).is_file() for exe in
               ("postgres", "pg_ctl", "initdb", "pg_basebackup", "psql")):
            return path
    raise LabError("Se requiere PostgreSQL 16 con herramientas de servidor y cliente")


def isolated_env(work):
    # In particular, never copy PGHOST, PGPORT, PGSERVICE, PGDATA or PGOPTIONS.
    return dict(HOME=str(work), TMPDIR=str(work), PATH="/usr/bin:/bin",
                LC_ALL="C", TZ="UTC", PGCONNECT_TIMEOUT="3", PGTZ="UTC")


class Node:
    def __init__(self, root, name):
        require(name in ("a", "b", "c"), "Nodo desconocido")
        self.bin = pg16()
        self.root = root
        self.env = isolated_env(root)
        self.data = root / ("data_" + name)
        self.sock = root / ("socket_" + name)
        self.log = root / (name + ".log")
        self.sock.mkdir(mode=0o700)
        self.name = name
        self.started = False

    def call(self, exe, *args, check=True, timeout=40, sql=None):
        proc = subprocess.run([self.bin / exe, *args], cwd=self.root, env=self.env,
                              text=True, input=sql, capture_output=True, timeout=timeout)
        if check and proc.returncode:
            detail = proc.stderr or proc.stdout
            if exe == "pg_ctl" and self.log.exists():
                detail += self.log.read_text(errors="replace")[-400:]
            raise LabError(f"{exe} ({self.name}): {detail[-650:].strip()}")
        return proc

    def client(self):
        return ["-h", str(self.sock), "-p", "5432", "-U", "mb39", "-w"]

    def query(self, sql):
        return self.call("psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                         *self.client(), "-d", "postgres", sql=sql, timeout=12).stdout.strip()

    def init(self):
        self.call("initdb", "-D", self.data, "--locale=C", "-E", "UTF8",
                  "--auth-host=reject", "--auth-local=trust", "-U", "mb39")
        with (self.data / "postgresql.conf").open("a") as config:
            config.write("""
listen_addresses = ''
unix_socket_permissions = 0700
shared_buffers = 12MB
max_connections = 12
max_wal_senders = 4
wal_level = replica
wal_keep_size = 32MB
hot_standby = on
fsync = on
full_page_writes = on
synchronous_commit = remote_apply
""")

    def start(self):
        self.started = True  # clean up even on partial startup
        self.call("pg_ctl", "-D", self.data, "-l", self.log, "-w", "-t", "25",
                  "-o", f"-k {self.sock} -p 5432", "start")
        identity = self.query("SELECT current_setting('data_directory'), "
                              "current_setting('listen_addresses'), inet_server_addr() IS NULL;")
        require(identity == str(self.data) + "||t", "Instancia no aislada")

    def stopped(self):
        return (self.call("pg_ctl", "-D", self.data, "status", check=False).returncode == 3
                and not (self.data / "postmaster.pid").exists()
                and not (self.sock / ".s.PGSQL.5432").exists())

    def stop(self):
        if not self.started:
            return
        if not self.stopped():
            self.call("pg_ctl", "-D", self.data, "-w", "-t", "25", "-m", "fast", "stop")
        require(self.stopped(), "No se pudo confirmar la parada")
        self.started = False

    def follow(self, primary):
        self.call("pg_basebackup", *primary.client(), "-D", self.data,
                  "--checkpoint=fast", "--wal-method=stream", "--no-slot", timeout=75)
        # A promoted node must not inherit a wait for the old standby.
        with (self.data / "postgresql.auto.conf").open("a") as out:
            out.write("\nsynchronous_standby_names = ''\n")
            out.write("primary_conninfo = 'host=%s port=5432 user=mb39 application_name=lab39'\n"
                      % primary.sock)
        (self.data / "standby.signal").touch()
        self.start()
        require(self.query("SELECT pg_is_in_recovery(), current_setting('transaction_read_only');")
                == "t|on", "La réplica debe estar en solo lectura")
        primary.query("ALTER SYSTEM SET synchronous_standby_names = 'lab39';")
        primary.query("SELECT pg_reload_conf();")
        wait_for(lambda: primary.query(
            "SELECT count(*) FROM pg_stat_replication WHERE application_name='lab39' "
            "AND state='streaming' AND sync_state='sync';") == "1", "réplica síncrona")
        require(primary.query("SHOW synchronous_commit;") == "remote_apply",
                "Se requiere confirmación de la réplica")

    def replayed(self, barrier):
        return self.query("SELECT pg_is_in_recovery() AND NOT pg_is_wal_replay_paused() "
                          f"AND pg_last_wal_replay_lsn() >= '{barrier}'::pg_lsn;") == "t"

    def promote_after(self, former, barrier):
        if not former.stopped():
            raise WriterActive("El anterior sigue activo")
        if not self.replayed(barrier):
            raise ReplicaNotReady("Falta reproducir operaciones confirmadas")
        self.call("pg_ctl", "-D", self.data, "-w", "-t", "25", "promote")
        wait_for(lambda: self.query("SELECT NOT pg_is_in_recovery();") == "t", "promoción")


# Amounts in cents. The request key identifies intent, not the amount.
SCHEMA = """
CREATE TABLE events (
  request_id text PRIMARY KEY, kind text NOT NULL, cents integer NOT NULL
);
CREATE FUNCTION record_once(k text, operation text, amount integer)
RETURNS text LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO events VALUES (k, operation, amount) ON CONFLICT DO NOTHING;
  IF FOUND THEN RETURN 'new'; END IF;
  IF EXISTS (SELECT 1 FROM events WHERE request_id=k AND kind=operation AND cents=amount)
  THEN RETURN 'replay'; END IF;
  RETURN 'conflict';
END $$;
"""
BATCH = """
SELECT record_once('start','opening',100000);
SELECT record_once('o1','order',0);
SELECT record_once('w1','withdrawal',-7500);
SELECT record_once('c1','commission',-200);
SELECT record_once('r1','risk_scan',0);
"""
TOTALS = ("SELECT count(*),sum(cents),count(*) FILTER (WHERE kind='order'),"
          "count(*) FILTER (WHERE kind='withdrawal') FROM events;")


def exercise(a, b, c):
    a.init()
    a.start()
    b.follow(a)
    a.query(SCHEMA)
    require(a.query(BATCH).splitlines() == ["new"] * 5, "Carga sintética")
    barrier = a.query("SELECT pg_current_wal_flush_lsn();")
    wait_for(lambda: b.replayed(barrier), "última confirmación")
    require(a.query(TOTALS) == b.query(TOTALS) == "5|92300|1|1", "Diferencias antes del relevo")
    # A network incident is not proof that the old writer was fenced.
    try:
        b.promote_after(a, barrier)
    except WriterActive:
        pass
    else:
        raise LabError("Se permitió un segundo escritor")

    # Simulate a stalled standby without acknowledging financial writes.
    b.query("SELECT pg_wal_replay_pause();")
    wait_for(lambda: b.query("SELECT pg_is_wal_replay_paused();") == "t", "pausa del ensayo")
    require(not b.replayed(barrier), "No se detectó la pausa de la réplica")
    # A WAL marker, never an order, intentionally ahead of the paused replica.
    barrier = a.query("SELECT pg_create_restore_point('mb39_barrier');")
    a.stop()
    try:
        b.promote_after(a, barrier)
    except ReplicaNotReady:
        pass
    else:
        raise LabError("Se promovió una réplica atrasada")
    b.query("SELECT pg_wal_replay_resume();")
    wait_for(lambda: b.replayed(barrier), "reanudación de la réplica")
    start = time.monotonic()
    b.promote_after(a, barrier)
    require(b.query(TOTALS) == "5|92300|1|1", "Pérdida de datos al promover")
    elapsed = round(time.monotonic() - start, 3)

    # Rebuild an independent reserve from B. A's old data is never restarted.
    c.follow(b)
    require(b.query(BATCH).splitlines() == ["replay"] * 5, "Solicitud repetida")
    require(b.query("SELECT record_once('w1','withdrawal',-8800);") == "conflict",
            "La misma clave con otro importe debe rechazarse")
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(b.query, ["SELECT record_once('o2','order',0);"] * 2))
    require(sorted(replies) == ["new", "replay"], "Doble envío concurrente")
    barrier = b.query("SELECT pg_current_wal_flush_lsn();")
    wait_for(lambda: c.replayed(barrier), "nueva reserva")
    require(a.stopped() and b.query(TOTALS) == c.query(TOTALS) == "6|92300|2|1",
            "Diferencias al reconstruir la reserva")
    return {"result": "ok", "scope": "synthetic_pg16_same_host", "promotion_seconds": elapsed,
            "writer_guard": True, "paused_guard": True, "replays_ignored": 6,
            "concurrent_retry": True,
            "conflict_rejected": True, "orders": 2, "withdrawals": 1,
            "events": 6, "cents": 92300, "reserve_rebuilt": True}


def run():
    require(os.geteuid() != 0, "Ejecutar sin sudo")
    pg16()
    root = Path(tempfile.mkdtemp(prefix="mb39_", dir="/tmp")).resolve()
    nodes = []
    try:
        require(root.parent == Path("/tmp").resolve() and " " not in str(root),
                "Ruta temporal incompatible")
        require(shutil.disk_usage(root).free >= 512 * 1024**2, "Se requieren 512 MiB libres")
        nodes = [Node(root, n) for n in "abc"]
        return exercise(*nodes)
    finally:
        failures = []
        for node in reversed(nodes):
            try:
                node.stop()
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            raise LabError(f"Revisar laboratorio temporal {root}: {failures}")
        shutil.rmtree(root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--simulate", required=True, action="store_true",
                        help="Create temporary local clusters with synthetic data only.")
    parser.parse_args()
    def interrupt(signum, frame):
        raise LabError("Ensayo interrumpido")

    signal.signal(signal.SIGHUP, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        result = run()
    except (LabError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Laboratorio 39 detenido: {error}\n")
    print(json.dumps(dict(result, cleaned=True), sort_keys=True))

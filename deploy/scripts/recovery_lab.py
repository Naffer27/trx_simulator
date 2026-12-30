"""Run the actual backup and drill scripts against a disposable, socket-only cluster.

No caller-supplied DB, remote, Django settings, paths or customer data. A local
rclone backend exercises the transfer code, not the production storage provider.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

SCRIPTS = Path(__file__).resolve().parent
STATE = Path("/var/lib/money-recovery")
# A minimal Django project. This check runs before restore_drill drops its target.
CHECK = r'''
import os, re, sys, tarfile, secrets
from pathlib import Path
from django.conf import settings
from django.core.management import call_command
import django

root = Path(__file__).resolve().parent
db = os.environ['DB_NAME']
seed = sys.argv[1:] == ['seed']
if (not re.fullmatch('mb_fixture' if seed else 'trx_restore_drill_[0-9]{14}_[0-9a-f]{8}', db)
        or os.environ['DB_HOST'] != str(root) or os.environ['DB_USER'] != 'mb_lab'):
    raise RuntimeError("Isolation")
settings.configure(SECRET_KEY=secrets.token_hex(32), USE_TZ=True,
    INSTALLED_APPS=['django.contrib.auth','django.contrib.contenttypes','django.contrib.sessions'],
    DATABASES={'default':dict(ENGINE='django.db.backends.postgresql', NAME=db, USER='mb_lab',
                              HOST=str(root), PORT=55432)})
django.setup()
from django.db import connection
with connection.cursor() as cur:
    cur.execute("SELECT inet_server_addr() is null, current_setting('data_directory'),current_database()")
    if cur.fetchone() != (True, str(root/'pg'), db):
        raise RuntimeError("Wrong cluster")
    if seed:
        call_command('migrate', interactive=False, verbosity=0)
        cur.execute("CREATE TABLE receipt (id integer PRIMARY KEY, attachment text UNIQUE)")
        cur.execute("INSERT INTO receipt SELECT n,'receipt-'||n FROM generate_series(1,3) n")
        cur.execute("CREATE TABLE entry (id integer PRIMARY KEY, parent integer REFERENCES receipt, amount numeric(14,2))")
        cur.execute("""INSERT INTO entry SELECT n,1+n%3, CASE WHEN n%2=0 THEN 1.23 ELSE -1.23 END
                       FROM generate_series(1,10000) n""")
    else:
        call_command('migrate', check_unapplied=True, interactive=False, plan=True, verbosity=0)
        from django.db.migrations.executor import MigrationExecutor
        executor=MigrationExecutor(connection)
        if executor.migration_plan(executor.loader.graph.leaf_nodes()):
            raise RuntimeError("Pending schema")
        cur.execute("""SELECT count(*),sum(amount),count(DISTINCT parent),
            bool_and(parent=1+id%3 AND amount=CASE WHEN id%2=0 THEN 1.23 ELSE -1.23 END)
            FROM entry""")
        if cur.fetchone() != (10000,0,3,True):
            raise RuntimeError("Ledger")
        cur.execute("SELECT attachment FROM receipt ORDER BY id")
        expected=[row[0] for row in cur.fetchall()]
        if expected != ['receipt-1','receipt-2','receipt-3']:
            raise RuntimeError("References")
        with tarfile.open(next((root/'objects').glob('*.tar'))) as archive:
            members={m.name.removeprefix('./'):m for m in archive if m.isfile()}
            if set(members)!=set(expected) or any(archive.extractfile(members[n]).read()!=n.encode() for n in expected):
                raise RuntimeError("Attachments")
'''


def exercise(sources=("local", "offsite")):
    if os.geteuid() == 0 or not sources or not set(sources) <= {"local", "offsite"}:
        raise RuntimeError("Run as an unprivileged user")
    pg = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mb-restore-") as td:
        root = Path(td).resolve()
        for name in ("data", "meta", "media", "remote", "objects", "work"):
            (root/name).mkdir(mode=0o700)
        (root/"config").write_text("[lab]\ntype = local\n")
        (root/"manage.py").write_text(CHECK)
        for n in range(1, 4):
            name = "receipt-" + str(n)
            (root/"media"/name).write_text(name)
        env = dict(PATH=f"{pg}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin",
                   HOME=str(root), TMPDIR=str(root/"work"), LC_ALL="C", PGCONNECT_TIMEOUT="4",
                   DB_HOST=str(root), DB_PORT="55432", DB_USER="mb_lab", DB_NAME="mb_fixture",
                   BACKUP_DIR=str(root/"data"), BACKUP_METADATA_PATH=str(root/"meta"),
                   RCLONE_CONFIG=str(root/"config"), RCLONE_REMOTE="lab",
                   RCLONE_REMOTE_PATH=str(root/"remote"), MEDIA_RCLONE_REMOTE_PATH=str(root/"objects"),
                   MEDIA_ROOT=str(root/"media"), OFFSITE_SCRATCH_DIR=str(root/"work"),
                   RESTORE_DRILL_SCRATCH_DIR=str(root/"work"), MEDIA_ARCHIVE_SCRATCH_DIR=str(root/"work"),
                   MEDIA_RESTORE_DRILL_SCRATCH_DIR=str(root/"work"), RESTORE_DRILL_DB_USER="mb_lab",
                   RESTORE_DRILL_DB_PASSWORD=secrets.token_hex(20), RESTORE_DRILL_APP_DIR=str(root),
                   RESTORE_DRILL_MANAGE_PY=str(root/"manage.py"), RESTORE_DRILL_PYTHON=sys.executable)
        def run(*cmd):
            subprocess.run(cmd, env=env, cwd=root, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, check=True, timeout=120)

        def job(script, *args):
            run("/bin/bash", SCRIPTS/(script+".sh"), *args)
            return json.loads((root/"meta"/(script+"_success.json")).read_bytes()) if script.endswith("drill") else None

        run(pg/"initdb", "-D", root/"pg", "--auth-local=trust", "--auth-host=reject",
            "--no-sync", "--locale=C", "-E", "UTF8", "-U", "mb_lab")
        ctl = (pg/"pg_ctl", "-D", root/"pg", "-w", "-t", "30")
        try:
            run(*ctl, "-l", root/"pg.log", "-o",
                f"-c listen_addresses='' -k {root} -p 55432 -c shared_buffers=16MB -c max_connections=12", "start")
            run(pg/"createdb", "-h", root, "-p", "55432", "-U", "mb_lab", "mb_fixture")
            run(sys.executable, "-IB", root/"manage.py", "seed")
            job("backup_postgres")
            job("backup_media_offsite")
            if job("media_restore_drill")["file_count"] != 3:
                raise RuntimeError("Inventory")
            if "offsite" in sources:
                job("backup_offsite")
                db, remote = (json.loads((root/"meta"/(name+"_success.json")).read_bytes())
                              for name in ("backup", "offsite"))
                if remote["source_timestamp_utc"] != db["timestamp_utc"] or remote["sha256"] != db["sha256"]:
                    raise RuntimeError("Origin")
            for source in sources:
                result = job("restore_drill", "--source", source)
                if result["source"] != source or "django_migrate_check" not in result["checks_passed"]:
                    raise RuntimeError("Restore")
            return list(sources)
        finally:
            if (root/"pg/postmaster.pid").exists():
                run(*ctl, "-m", "fast", "stop")


def publish(success, elapsed):
    # Only anonymous lab outcomes. No backup paths, output, identity or database names.
    report = STATE/"summary.json"
    history = []
    if report.exists() and not report.is_symlink() and report.stat().st_size <= 16384:
        try:
            history = json.loads(report.read_bytes())["runs"][:11]
        except (KeyError, TypeError, ValueError):
            pass
    row = dict(at=datetime.now(timezone.utc).isoformat(), ok=success, seconds=int(elapsed))
    with tempfile.NamedTemporaryFile(dir=STATE, mode="w", delete=False) as f:
        json.dump(dict(runs=[row, *history]), f)
        f.flush()
        os.fsync(f.fileno())
        os.fchmod(f.fileno(), 0o600)
    os.replace(f.name, report)


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--scheduled"]):
        raise SystemExit(2)
    start, success = time.monotonic(), False
    try:
        exercise()
        success = True
    finally:
        if sys.argv[1:] and os.environ.get("STATE_DIRECTORY") == str(STATE):
            publish(success, time.monotonic()-start)
    print("OK · PostgreSQL temporal · local y remoto simulado · 10000 movimientos · 3 adjuntos")

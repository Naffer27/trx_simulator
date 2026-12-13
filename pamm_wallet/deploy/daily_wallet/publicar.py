"""Publish the tested option on the isolated PAMM services; enable only Big deal."""
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from urllib.parse import urlsplit

PKG = Path(__file__).resolve().parent
STAGE = Path.cwd().resolve()
REPO = Path("/opt/trx_sim")
SNIPPET = Path("/etc/nginx/snippets/money-pamm-web-http.conf")
OFFER = "money-pamm-ofertas-ensayo.service"
WEB = "money-pamm-web-http.service"
REAL = "daphne.service"
PYTHON = REPO/"venv-security-a9243aa/bin/python"
MANIFEST = json.loads((PKG/"manifest.json").read_text())
EXTRA = """
# Vistas del reparto diario, servidas por la web PAMM.
location ~ ^/(?:pamm/adelanto/fondos/crear/|deposit/history/|api/wallet-balance/|accounts/)$ {
    proxy_pass http://127.0.0.1:18986;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
"""


def output(*cmd):
    return subprocess.check_output(cmd, text=True).strip()


def run(*cmd, **kwargs):
    subprocess.run(cmd, check=True, **kwargs)


def prop(unit, key):
    return output("systemctl", "show", unit, "-p", key, "--value")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def replace_file(src, dest):
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        shutil.copyfile(src, tmp)
        tmp.chmod((dest.stat().st_mode & 0o777) if dest.exists() else 0o644)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def backup_db(src, dest):
    with closing(sqlite3.connect(src.as_uri()+"?mode=ro", uri=True, timeout=10)) as a:
        with closing(sqlite3.connect(dest)) as b:
            a.backup(b)


def fund(mode, app, db):
    return json.loads(output(PYTHON, "-IB", PKG/"big_deal.py", mode, app, db))


def healthy(public=False):
    host = "moneybrokersglobal.com"
    for path in ("/pamm/adelanto/fondos/crear/", "/deposit/history/", "/api/wallet-balance/"):
        c = http.client.HTTPSConnection(host, timeout=4) if public else http.client.HTTPConnection("127.0.0.1", 18986, timeout=4)
        try:
            c.request("GET", path, headers={"Host": host, "X-Forwarded-Proto": "https"})
            r = c.getresponse()
            if r.status != 302 or not urlsplit(r.getheader("Location", "")).path.endswith("/login/"):
                return False
        finally:
            c.close()
    c = http.client.HTTPConnection("127.0.0.1", 18977, timeout=4)
    try:
        c.request("GET", "/ingresar/", headers={"Host":"127.0.0.1"})
        return c.getresponse().status == 200
    finally:
        c.close()


def wait(public=False):
    for _ in range(20):
        try:
            if healthy(public):
                return
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(.5)
    raise RuntimeError("No se confirmó la salud de las páginas PAMM.")


def main():
    app = Path(prop(OFFER, "WorkingDirectory")).resolve(strict=True)
    if not app.is_relative_to(Path.home()/".local/state/money-pamm-ensayos"):
        raise RuntimeError("Directorio inesperado del servicio de ensayos.")
    db = (app.parent/"estado/estado-reparto/pamm.sqlite3").resolve(strict=True)
    targets = {k: (app if k.startswith("app/") else REPO)/k.split("/", 1)[1] for k in MANIFEST}
    pid = prop(REAL, "MainPID")
    if not pid.isdigit() or int(pid) <= 1 or prop(REAL,"ActiveState") != "active":
        raise RuntimeError("No se pudo identificar el proceso real.")
    enabled = fund("inspect", app, db)
    snippet = SNIPPET.read_text()
    if all(sha(targets[k]) == hashes[1] for k, hashes in MANIFEST.items()) and enabled["modo"] == "wallet" and EXTRA in snippet:
        wait(True)
        return enabled
    if EXTRA in snippet or any(sha(targets[k]) != v[0] for k,v in MANIFEST.items()):
        raise RuntimeError("Algún archivo cambió respecto de la base ensayada; no se aplicó esta publicación.")
    if "127.0.0.1:18986" not in snippet:
        raise RuntimeError("No se encontró la ruta del proceso web PAMM.")
    # Every rehearsal uses a consistent backup of today's actual isolated data.
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=STAGE))
    os.chdir(run_dir)
    t = run_dir/"trial"
    t.mkdir()
    shutil.copytree(app,t/"app",ignore=shutil.ignore_patterns("__pycache__",".git",".env","*.sqlite3","*.sqlite3-*"))
    base = run_dir/"original"
    for key, path in targets.items():
        dest = base/key
        dest.parent.mkdir(parents=True,exist_ok=True)
        if path.exists():
            shutil.copy2(path,dest)
            if key.startswith("web/"):
                (t/key).parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(path,t/key)
    run("git","apply","--check",PKG/"daily-wallet.patch",cwd=t)
    run("git","apply",PKG/"daily-wallet.patch",cwd=t)
    for k,v in MANIFEST.items():
        if sha(t/k) != v[1]:
            raise RuntimeError("El candidato difiere del commit: "+k)
        if k.endswith(".py"):
            compile((t/k).read_bytes(),k,"exec")
    backup_db(db,t/"pamm.sqlite3")
    trial_result = fund("rehearse",t/"app",t/"pamm.sqlite3")
    (run_dir/"ensayo.json").write_text(json.dumps(trial_result))
    print("CIERRE VERIFICADO EN COPIA", json.dumps(trial_result,ensure_ascii=False), flush=True)
    old, new = run_dir/"nginx.original", run_dir/"nginx.nuevo"
    old.write_text(snippet); new.write_text(snippet+EXTRA)
    run("sudo","-v")
    enable_committed = False
    routed = False
    touched = []
    try:
        for k,path in targets.items():
            if sha(path) != MANIFEST[k][0]:
                raise RuntimeError("El archivo cambió antes de instalar: "+k)
            replace_file(t/k,path)
            touched.append(k)
        run("sudo","systemctl","restart", OFFER, WEB)
        wait()
        if SNIPPET.read_text() != snippet:
            raise RuntimeError("La configuración de Nginx cambió durante el ensayo.")
        run("sudo","install","-m","0644",new,SNIPPET)
        routed = True
        run("sudo","nginx","-t")
        run("sudo","systemctl","reload","nginx")
        wait(True)
        if prop(REAL,"MainPID") != pid:
            raise RuntimeError("El proceso real cambió durante la comprobación.")
        if any(sha(targets[k]) != h[1] for k,h in MANIFEST.items()):
            raise RuntimeError("La verificación final de los archivos falló.")
        # Switching the offer is the last mutation, after the service is healthy.
        backup_db(db,run_dir/"antes-de-activar.sqlite3")
        result = fund("enable",app,db)
        enable_committed = True
        final = fund("inspect",app,db)
        if result["modo"] != "wallet" or final["modo"] != "wallet" or not final["desde"]:
            raise RuntimeError("No se ha podido confirmar la activación.")
        return final
    except BaseException:
        # If enable committed but its stdout failed, preserve the code that handles it.
        if enable_committed or fund("inspect",app,db)["modo"] == "wallet":
            raise
        for k in reversed(touched):
            if sha(targets[k]) != MANIFEST[k][1]:
                raise RuntimeError("Cambio concurrente al revertir: "+k)
            if (base/k).exists():
                replace_file(base/k,targets[k])
            else:
                targets[k].unlink()
        if routed:
            run("sudo","install","-m","0644",old,SNIPPET)
            run("sudo","nginx","-t")
            run("sudo","systemctl","reload","nginx")
        if touched:
            run("sudo","systemctl","restart",OFFER,WEB)
        raise

if __name__ == "__main__":
    os.umask(0o077)
    private = Path.home()/".local/state/money-pamm-ensayos"
    if STAGE.parent != private or not STAGE.name.startswith("diario-big-deal."):
        raise RuntimeError("La publicación debe ejecutarse en su carpeta privada.")
    with (private/"reparto-diario.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        record = main()
        (STAGE/"activado.json").write_text(json.dumps(record, ensure_ascii=False, indent=2)+"\n")
        print("BIG DEAL CON REPARTO DIARIO VERIFICADO", json.dumps(record,ensure_ascii=False),flush=True)

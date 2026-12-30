"""Smoke test the exact Nginx observer on isolated Unix sockets, without TCP or real data."""
import json
from pathlib import Path
import os
import socket
import subprocess as sp
import sys
import tempfile
import time
import observer


def check():
    with tempfile.TemporaryDirectory(prefix='edge40-',dir='/tmp') as folder:
        root=Path(folder)
        here=Path(__file__).resolve().parent
        endpoint=root/'nginx.sock'
        log=root/'events.sock'
        snippet=(here/'money-ddos.conf').read_text().replace('/run/money-ddos-input.sock',str(log))
        cfg=root/'nginx.conf'
        www=root/'www'
        www.mkdir()
        (www/'index.html').write_text('local')
        cfg.write_text(f"""worker_processes 1;
daemon off;
pid {root}/nginx.pid;
error_log {root}/error.log warn;
events {{ worker_connections 64; }}
http {{
  access_log off;
  client_body_temp_path {root}/b;
  proxy_temp_path {root}/p;
  fastcgi_temp_path {root}/f;
  scgi_temp_path {root}/s;
  uwsgi_temp_path {root}/u;
  {snippet}
  server {{
    listen unix:{endpoint};
    server_name moneybrokersglobal.com charts.moneybrokersglobal.com;
    include {here}/real-ip.conf;
    root {www};
    location / {{ try_files /index.html =404; }}
    location /api/ {{ return 503; }}
  }}
}}""".replace('  access_log off;\n',''))
        cmd=['/usr/sbin/nginx','-p',str(root)+'/', '-e',str(root/'boot.log'),'-c',str(cfg)]
        sp.run(cmd+['-t'],check=True,timeout=10)
        win=observer.Window()
        with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as s:
            s.bind(str(log))
            s.settimeout(3)
            proc=sp.Popen(cmd)
            try:
                for _ in range(100):
                    if endpoint.exists():break
                    time.sleep(.025)
                for domain,path,status in [('moneybrokersglobal.com','/login/?hidden=private',200),
                                           ('charts.moneybrokersglobal.com','/api/health/',503)]:
                    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as c:
                        c.settimeout(4)
                        c.connect(str(endpoint))
                        c.sendall(f"GET {path} HTTP/1.1\r\nHost: {domain}\r\nConnection: close\r\n\r\n".encode())
                        response=b''
                        while True:
                            block=c.recv(1024)
                            if not block:break
                            response+=block
                        assert int(response.split()[1])==status, response[:22]
                    msg=s.recv(512)
                    assert b'private' not in msg and b'/login' not in msg
                    assert win.record(msg,int(time.time())),msg[:120]
                from collections import Counter
                summ=sum(win.minutes.values(),Counter())
                assert summ==Counter(total=2,money=1,charts=1,auth=1,api=1,errors=1),summ
                print("OK · Money y Charts · Nginx aislado, sin TCP · etiqueta privada omitida")
            finally:
                proc.terminate()
                proc.wait(timeout=8)


if __name__=='__main__':
    check()

"""Disposable Redis with no TCP listener for tests that exercise the real client."""
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from django.test import override_settings


@contextmanager
def isolated_redis():
    exe = shutil.which("redis-server")
    if not exe:
        raise unittest.SkipTest("redis-server is required for the isolated cache test")
    with tempfile.TemporaryDirectory(prefix="mb39redis_", dir="/tmp") as directory:
        sock = Path(directory) / "r.sock"
        server = subprocess.Popen(
            [exe, "--port", "0", "--unixsocket", str(sock), "--unixsocketperm", "700",
             "--save", "", "--appendonly", "no", "--daemonize", "no", "--dir", directory],
            cwd=directory, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
        )
        try:
            until = time.monotonic() + 5
            while not sock.is_socket():
                if server.poll() is not None or time.monotonic() > until:
                    raise RuntimeError("Private Redis did not start")
                time.sleep(0.02)
            url = f"unix://{sock}?db=0"
            with override_settings(REDIS_URL=url):
                yield url
        finally:
            if server.poll() is None:
                server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()

"""Run original core tests in an isolated temporary copy, denying non-loopback sockets."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

CORE = Path(__file__).resolve().parent / "core"
HARNESS = r"""
import ipaddress, socket, unittest
original_connect = socket.socket.connect
original_connect_ex = socket.socket.connect_ex
original_getaddrinfo = socket.getaddrinfo
def check(host):
    if host == 'localhost':
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise RuntimeError('External networking is disabled for portfolio tests')
def connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        check(address[0])
    return original_connect(self, address)
def connect_ex(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        check(address[0])
    return original_connect_ex(self, address)
def getaddrinfo(host, *args, **kwargs):
    if host is not None:
        check(host)
    return original_getaddrinfo(host, *args, **kwargs)
socket.socket.connect = connect
socket.socket.connect_ex = connect_ex
socket.getaddrinfo = getaddrinfo
suite = unittest.defaultTestLoader.discover('.')
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() else 1)
"""
if __name__ == "__main__":
    env = {k:v for k,v in os.environ.items() if not any(
        term in k.upper() for term in ("ETORO", "OPENAI", "FRED", "FARHANG", "API_KEY", "TOKEN", "SECRET")
    )}
    env["AGENT_IGNORE_OPERATOR_SETTINGS"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with tempfile.TemporaryDirectory() as temp:
        target = Path(temp) / "core"
        shutil.copytree(CORE, target, ignore=shutil.ignore_patterns(".env", "__pycache__", "*.log", "*.pyc"))
        raise SystemExit(subprocess.call([sys.executable, "-c", HARNESS], cwd=target, env=env))

"""Roda um comando com timeout; se estourar, mata a arvore do processo filho.

Uso: python run_timeout.py <timeout_s> <log> -- cmd args...
"""
import subprocess
import sys
import time

timeout = float(sys.argv[1])
log = sys.argv[2]
cmd = sys.argv[sys.argv.index("--") + 1:]
t0 = time.time()
with open(log, "w", encoding="utf-8", errors="replace") as f:
    proc = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT)
    try:
        rc = proc.wait(timeout=timeout)
        status = f"exit={rc}"
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True)
        proc.wait()
        status = "TIMEOUT (killed)"
dt = time.time() - t0
print(f"{status} after {dt:.1f}s")
with open(log, encoding="utf-8", errors="replace") as f:
    sys.stdout.write(f.read()[-4000:])

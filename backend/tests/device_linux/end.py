import os, signal, sys, time
def start():
    """Start time in clock ticks; None: surely no such process. Any other error gets out."""
    try:
        with open("/proc/%d/stat" % N) as f: s = f.read().rpartition(")")[2].split()
    except (FileNotFoundError, ProcessLookupError): return None
    return None if s[0] in "ZX" else int(s[19])
def same(now): return now is not None and abs(now - T) <= os.sysconf("SC_CLK_TCK")
try:
    now = start()
    if now is None: print("gone"); sys.exit()
    if not same(now): print("other"); sys.exit()
    try: os.kill(N, signal.SIGTERM)
    except ProcessLookupError: pass
    until = time.monotonic() + 10
    while time.monotonic() < until:
        if not same(start()): print("ended"); sys.exit()
        time.sleep(0.05)
    print("not ended")
except Exception: print("unsure")

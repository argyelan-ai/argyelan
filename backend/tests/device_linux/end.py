import os, signal, sys, time
def start():
    try:
        with open("/proc/%d/stat" % N) as f: s = f.read().rpartition(")")[2].split()
    except OSError: return None
    return None if s[0] in "ZX" else int(s[19])
now = start()
if now is None: print("gone"); sys.exit()
if now != T: print("other"); sys.exit()
try: os.kill(N, signal.SIGTERM)
except PermissionError: print("not ours"); sys.exit()
except ProcessLookupError: pass
until = time.monotonic() + 10
while time.monotonic() < until:
    if start() != T: print("ended"); sys.exit()
    time.sleep(0.05)
print("not ended")

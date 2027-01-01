import base64, ctypes, os, select, signal, subprocess, sys, time
buf = b""
def line(wait):
    """One line of the input; None: nothing came in time; at the end of the input: what came, or ""."""
    global buf
    until = time.monotonic() + wait
    while b"\n" not in buf:
        if not select.select([0], [], [], max(0, until - time.monotonic()))[0]: return None
        got = os.read(0, 65536)
        if not got:
            rest, buf = buf, b""
            return rest.decode()
        buf += got
    one, buf = buf.split(b"\n", 1)
    return one.decode()
def say(text):
    try: os.write(1, text.encode())
    except OSError: pass
def stat(pid):
    with open("/proc/%s/stat" % pid) as f: return f.read().rpartition(")")[2].split()
def under():
    """Every living process below this one. Orphans come back to it: it is the subreaper."""
    above = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try: s = stat(pid)
        except OSError: continue
        if s[0] not in "ZX": above[int(pid)] = int(s[1])
    found, new = set(), {os.getpid()}
    while new:
        new = {p for p, up in above.items() if up in new} - found
        found |= new
    return found
def leave(*_):
    global why
    why = "stopped"
def reap():
    global code
    try:
        while True:
            pid, status = os.waitpid(-1, os.WNOHANG)
            if not pid: break
            if pid == child.pid: code = os.waitstatus_to_exitcode(status)
    except ChildProcessError: pass
n, limit = line(30).split()
say("%s pid %d %s\n" % (n, os.getpid(), stat("self")[19]))
if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0):
    say(n + " end 70 no_job 0\n"); sys.exit(70)
why = code = None
signal.signal(signal.SIGTERM, leave)
both = line(30)
parts, _, size = both.rpartition(" ") if both else ("", "", "")
if size != "%d." % len(parts):
    say(n + " end 75 no_script 0\n"); sys.exit(75)
work, script = parts.split()
child = subprocess.Popen([sys.executable, "-c", base64.b64decode(work).decode("utf-16-le")],
                         stdin=subprocess.PIPE, start_new_session=True)
child.stdin.write(("%s %d.\n" % (script, len(script))).encode()); child.stdin.close()
until = time.monotonic() + int(limit)
while why is None:
    reap()
    if code is not None: why = "done"
    elif line(0.05) is not None: why = "stopped"
    elif time.monotonic() > until: why = "time_limit"
left = len(under())
for _ in range(100):
    now = under()
    if not now: break
    for pid in now:
        try: os.kill(pid, signal.SIGKILL)
        except OSError: pass
    time.sleep(0.05); reap()
if under(): why = "not_ended"
if why != "done": code = 124
elif code < 0: code = 128 - code
say("\n%s end %d %s %d\n" % (n, code, why, left))

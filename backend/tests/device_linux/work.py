import base64, os, sys
script, _, size = sys.stdin.readline().rstrip("\n").rpartition(" ")
if size != "%d." % len(script):
    sys.exit("The script did not arrive; nothing ran.")
script = base64.b64decode(script).decode()
os.dup2(1, 2)
os.execvp("sh", ["sh", "-c", script])

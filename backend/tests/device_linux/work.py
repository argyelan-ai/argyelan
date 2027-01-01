import base64, os, sys
script = base64.b64decode(sys.stdin.readline()).decode()
os.dup2(1, 2)
os.execvp("sh", ["sh", "-c", script])

from agentop.core.tmux import Session


def _new(name):
    assert Session.new(name, "/tmp")


READ_RAW = """import os, sys, termios, tty
sys.stdout.write("\\x1b[?2004h"); sys.stdout.flush()
tty.setraw(0)
open(sys.argv[1] + ".ready", "w").close()
data = b""
while b"done" not in data:
    data += os.read(0, 1024)
open(sys.argv[1] + ".tmp", "wb").write(data)
os.rename(sys.argv[1] + ".tmp", sys.argv[1])
"""

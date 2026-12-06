"""Run a service process and let the harness crash, hang and restore it (port 9100).

SIGKILL = crash/outage, SIGSTOP = hang (clients time out). Unexpected exits restart after 1 s.
Usage: supervisor.py [--workers N] -- command ...
"""
import json
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

args = sys.argv[1:]
workers = int(args[1]) if args[0] == "--workers" else 1
command = args[args.index("--") + 1:]

lock = threading.Lock()
children: list[subprocess.Popen] = []
restart_at = 0.0  # None while deliberately stopped


def spawn():
    children[:] = [subprocess.Popen(command) for _ in range(workers)]


def kill():
    for child in children:
        child.kill()
        child.wait()
    children.clear()


def watch():
    global restart_at
    while True:
        with lock:
            if children:
                for i, child in enumerate(children):
                    if child.poll() is not None:
                        time.sleep(1)
                        children[i] = subprocess.Popen(command)
            elif restart_at is not None and time.monotonic() >= restart_at:
                spawn()
        time.sleep(0.1)


class Control(BaseHTTPRequestHandler):
    def do_POST(self):
        global restart_at
        url = urlparse(self.path)
        down = parse_qs(url.query).get("down")
        with lock:
            if url.path == "/kill":  # down=<s>: restart later; no down: stay dead
                restart_at = time.monotonic() + float(down[0]) if down else None
                kill()
            elif url.path == "/pause":
                for child in children:
                    child.send_signal(signal.SIGSTOP)
            elif url.path == "/restore":  # idempotent: resume if hung, start if dead
                if children:
                    for child in children:
                        child.send_signal(signal.SIGCONT)
                else:
                    restart_at = 0.0
            else:
                self.send_error(404)
                return
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


threading.Thread(target=watch, daemon=True).start()
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
try:
    ThreadingHTTPServer(("0.0.0.0", 9100), Control).serve_forever()
finally:
    kill()

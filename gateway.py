"""Public HTTP router and supervisor for two independent companion workers."""
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HARI_PORT = int(os.getenv("HARI_INTERNAL_PORT", "8001"))
FAMILY_PORT = int(os.getenv("FAMILY_INTERNAL_PORT", "8002"))
PUBLIC_PORT = int(os.getenv("PORT", "10000"))
AUDIO = re.compile(r"/audio/([HF])([A-Za-z0-9_-]{42})\.mp3")
MAX_REQUEST = 48_000
# Only forward headers needed by the app, including Android audio range requests.
REQUEST_HEADERS = ("Authorization", "Content-Type", "Accept", "Range")
RESPONSE_HEADERS = ("Content-Type", "Content-Length", "Cache-Control",
                    "Accept-Ranges", "Content-Range")

class Router(BaseHTTPRequestHandler):
    server_version = "PocketTarunGateway/1.0"
    def setup(self):
        super().setup()
        self.connection.settimeout(20)
    def log_message(self, *args):
        pass

    def respond(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self.route()
    def do_HEAD(self):
        self.route()
    def do_POST(self):
        self.route()

    def route(self):
        body = None
        path = self.path
        if path == "/" and self.command in ("GET", "HEAD"):
            ready = all(port_open(port) for port in (HARI_PORT, FAMILY_PORT))
            return self.respond(200 if ready else 503,
                                {"status": "ok" if ready else "starting"})
        if self.command == "POST":
            port = {"/chat": HARI_PORT, "/family/chat": FAMILY_PORT}.get(path)
            if port is None:
                return self.respond(404, {"error": "Not found"})
            if self.headers.get("Transfer-Encoding"):
                return self.respond(400, {"error": "Unsupported request encoding."})
            try:
                sizes = self.headers.get_all("Content-Length") or []
                if len(sizes) != 1:
                    raise ValueError()
                count = int(sizes[0])
                if not 0 < count <= MAX_REQUEST:
                    return self.respond(413, {"error": "Message is too large."})
                body = self.rfile.read(count)
                if len(body) != count:
                    raise ValueError()
            except (ValueError, OSError):
                return self.respond(400, {"error": "Invalid request."})
        elif self.command in ("GET", "HEAD"):
            audio = AUDIO.fullmatch(path)
            if audio:
                # Filename namespace routes identical-looking public audio URLs.
                port = HARI_PORT if audio.group(1) == "H" else FAMILY_PORT
            elif self.command == "GET":
                port = {"/health": HARI_PORT,
                        "/family/health": FAMILY_PORT}.get(path)
            else:
                port = None
            if port is None:
                return self.respond(404, {"error": "Not found"})
        else:
            return self.respond(405, {"error": "Method not allowed"})

        headers = {name: self.headers[name] for name in REQUEST_HEADERS
                   if self.headers.get(name) is not None}
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=80)
        started = False
        try:
            conn.request(self.command, path, body=body, headers=headers)
            response = conn.getresponse()
            self.send_response(response.status)
            for name in RESPONSE_HEADERS:
                value = response.getheader(name)
                if value is not None:
                    self.send_header(name, value)
            self.end_headers()
            started = True
            if self.command != "HEAD":
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (OSError, http.client.HTTPException):
            # If headers already went out, close rather than append a second HTTP response.
            if not started:
                try:
                    self.respond(502, {"error": "Companion server restarting. Try again."})
                except OSError:
                    pass
            self.close_connection = True
        finally:
            conn.close()

def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False

def child_env(audience, port):
    env = dict(os.environ)
    # Each child receives only its own conversation credentials.
    if audience == "hari":
        env.pop("GROQ_API_KEY", None)
        env.pop("FAMILY_PAIRING_TOKEN", None)
    else:
        env.pop("HARI_GROQ_API_KEY", None)
        env.pop("HARI_GROQ_MODEL", None)
        env.pop("PAIRING_TOKEN", None)
    env.pop("OPENAI_API_KEY", None)
    env.pop("HEYGEN_API_KEY", None)
    env.update(INTERNAL_PORT=str(port), PYTHONUNBUFFERED="1")
    return env

def main():
    ports = (PUBLIC_PORT, HARI_PORT, FAMILY_PORT)
    if len(set(ports)) != 3 or any(not 1 <= port <= 65535 for port in ports):
        raise SystemExit("Public, Hari and Family ports must be distinct valid ports.")
    hari_token = os.getenv("PAIRING_TOKEN", "").strip()
    family_token = os.getenv("FAMILY_PAIRING_TOKEN", "").strip()
    if hari_token and hari_token == family_token:
        raise SystemExit("The two pairing tokens must be different.")
    specs = {"hari": ("server.py", HARI_PORT),
             "family": ("server_family.py", FAMILY_PORT)}
    workers = {}
    restart_at = {}
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def launch(audience):
        filename, port = specs[audience]
        workers[audience] = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / filename)],
            cwd=str(ROOT), env=child_env(audience, port)
        )
        print(audience, "worker started PID", workers[audience].pid, flush=True)

    httpd = ThreadingHTTPServer(("0.0.0.0", PUBLIC_PORT), Router)
    httpd.timeout = 0.5
    try:
        for audience in specs:
            if port_open(specs[audience][1]):
                raise RuntimeError("Internal port is already in use: " + audience)
            launch(audience)
        print("Pocket Tarun gateway ready on public port", PUBLIC_PORT, flush=True)
        while not stopping:
            httpd.handle_request()
            for audience, process in list(workers.items()):
                if process.poll() is not None:
                    if audience not in restart_at:
                        restart_at[audience] = time.monotonic() + 2
                        print(audience, "worker stopped; restarting", flush=True)
                    if time.monotonic() >= restart_at[audience]:
                        launch(audience)
                        restart_at.pop(audience, None)
    finally:
        httpd.server_close()
        for process in workers.values():
            if process.poll() is None:
                process.terminate()
        for process in workers.values():
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

if __name__ == "__main__":
    main()

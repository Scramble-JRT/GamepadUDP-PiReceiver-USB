"""Read-only, bounded, loopback-only HTTP monitor."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).with_name("web")
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/monitor.css": ("monitor.css", "text/css; charset=utf-8"),
    "/monitor.js": ("monitor.js", "text/javascript; charset=utf-8"),
}


class MonitorHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(0.5)
        super().setup()

    def log_message(self, *args):
        pass

    def do_GET(self):
        port = self.server.server_port
        names = {"127.0.0.1", "localhost"}
        allowed = {f"{name}:{port}" for name in names}
        if port == 80:
            allowed.update(names)
        if self.headers.get("Host") not in allowed:
            self.send_error(403)
            return
        if self.path == "/state.json":
            body = json.dumps(self.server.snapshot(), separators=(",", ":")).encode()
            content_type = "application/json"
        elif self.path in self.server.assets:
            body, content_type = self.server.assets[self.path]
        else:
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; object-src 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionError, TimeoutError):
            pass


class Monitor(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port, snapshot):
        self.snapshot = snapshot
        self.assets = {url: ((ROOT / name).read_bytes(), content_type)
                       for url, (name, content_type) in ASSETS.items()}
        self.clients = threading.BoundedSemaphore(8)
        super().__init__(("127.0.0.1", port), MonitorHandler)

    def process_request(self, request, client_address):
        if not self.clients.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.clients.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.clients.release()

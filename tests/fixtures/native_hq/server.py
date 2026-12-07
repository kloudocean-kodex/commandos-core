from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from secrets import token_urlsafe
import webbrowser

from evidence import load_snapshot
from routes import HOST
from view import render


ROOT = "."
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; base-uri 'none'; frame-ancestors 'none'",
}


class HQHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def valid_origin(self):
        valid = (self.headers.get_all("Host", []) == [self.server.authority]
                 and self.headers.get_all("Origin", []) in ([], [self.server.origin]))
        if not valid:
            self.send_content(403, "Access denied.")
        return valid

    def authorized(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            morsel = cookie.get("CommandOSHQ")
            return morsel is not None and morsel.value == self.server.session_key
        except (KeyError, TypeError, ValueError):
            return False

    def send_content(self, status, content, content_type="text/plain; charset=utf-8", extra_headers=()):
        body = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", SECURITY_HEADERS["Content-Security-Policy"])
        self.send_header("X-Frame-Options", "DENY")
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        if not self.valid_origin():
            return self.send_content(403, "Access denied.")
        if self.path == "/unlock":
            return self.send_content(200, "Synthetic owner unlock")
        if self.path != self.server.dashboard_path:
            return self.send_content(404, "Address not found.")
        if not self.authorized():
            return self.send_content(303, "Open the owner session.",
                                     extra_headers=(("Location", "/unlock"),))
        return self.send_content(200, render(load_snapshot()), "text/html; charset=utf-8")

    do_HEAD = do_GET

    def do_POST(self):
        if not self.valid_origin():
            return self.send_content(403, "Access denied.")
        if self.path != "/session":
            return self.send_content(405, "Method not allowed.")
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if (length != 43 or self.headers.get("Content-Type") != "text/plain"
                or self.server.bootstrap_used
                or self.rfile.read(length) != self.server.bootstrap_key.encode("ascii")):
            return self.send_content(403, "Access denied.")
        self.server.bootstrap_used = True
        self.send_response(204)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", SECURITY_HEADERS["Content-Security-Policy"])
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Set-Cookie", f"CommandOSHQ={self.server.session_key}; HttpOnly; SameSite=Strict; Path={self.server.dashboard_path}")
        self.send_header("Location", self.server.dashboard_path)
        self.send_header("Content-Length", "0")
        self.end_headers()


class HQServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *, port=0, evidence_root=None, announce_owner=False):
        self.dashboard_path = "/owner-Synthetic123/"
        self.bootstrap_key = token_urlsafe(32)
        self.session_key = token_urlsafe(32)
        self.bootstrap_used = False
        self.evidence_root = evidence_root
        self.announce_owner = announce_owner
        super().__init__((HOST, port), HQHandler)
        self.authority = f"{HOST}:{self.server_port}"
        self.origin = "http://" + self.authority

    def start_url(self):
        return f"{self.origin}/unlock#{self.bootstrap_key}"

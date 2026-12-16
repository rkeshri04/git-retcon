"""The local HTTP server: token and Host checks, routes, security headers, static files."""
import json, os, secrets, socketserver, threading, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import repo
from .edit import batch, rewrite
from .purge import finish_purge, history_files, purge
from .repo import list_commits, people, repo_info

TOKEN = secrets.token_urlsafe(32)
PORT = 0
LOCK = threading.Lock()
HERE = os.path.dirname(os.path.abspath(__file__))


CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def read_asset(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(data)

    def json(self, code, obj):
        self.send(code, json.dumps(obj))

    def local_ok(self):  # blocks DNS-rebinding and cross-site requests
        return (self.headers.get("Host") or "").lower() in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def authed(self):
        return secrets.compare_digest((self.headers.get("X-Token") or "").encode(), TOKEN.encode())

    def do_GET(self):
        if not self.local_ok():
            return self.json(403, {"error": "forbidden"})
        u = urlparse(self.path)
        try:
            if u.path == "/":
                return self.send(200, read_asset("index.html").replace("__TOKEN__", TOKEN), "text/html")
            if u.path == "/style.css":
                return self.send(200, read_asset("style.css"), "text/css")
            if not self.authed():
                return self.json(403, {"error": "forbidden"})
            if u.path == "/api/info":
                return self.json(200, repo_info())
            if u.path == "/api/people":
                return self.json(200, {"people": people()})
            if u.path == "/api/files":
                return self.json(200, history_files(parse_qs(u.query).get("q", [""])[0]))
            if u.path == "/api/commits":
                q = parse_qs(u.query)
                skip = max(0, int(q.get("skip", ["0"])[0]))
                limit = min(500, max(1, int(q.get("limit", ["10"])[0])))
                return self.json(200, {"commits": list_commits(skip, limit)})
            self.json(404, {"error": "not found"})
        except Exception as e:
            self.json(400, {"error": str(e)})

    def do_POST(self):
        if not self.local_ok() or not self.authed():
            return self.json(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            if not 0 <= n <= 1_000_000:
                return self.json(413, {"error": "request too large"})
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path not in ("/api/edit", "/api/batch", "/api/purge", "/api/finish"):
                return self.json(404, {"error": "not found"})
            with LOCK:
                if self.path == "/api/batch":
                    return self.json(200, batch(body, bool(body.get("dry"))))
                if self.path == "/api/purge":
                    return self.json(200, purge(body, bool(body.get("dry"))))
                if self.path == "/api/finish":
                    return self.json(200, finish_purge(body))
                return self.json(200, rewrite(body["sha"], body))
        except Exception as e:
            self.json(400, {"error": str(e)})


class LocalServer(ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def serve(port, open_browser):
    """Bind to loopback only, print the address, and run until Ctrl+C."""
    global PORT
    srv = LocalServer(("127.0.0.1", port), Handler)
    PORT = srv.server_port
    url = f"http://127.0.0.1:{PORT}/"
    print(f"git-retcon  {repo.REPO}\n  {url}   (Ctrl+C to quit)")
    if open_browser:
        threading.Timer(0.4, webbrowser.open, [url]).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()

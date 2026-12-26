"""Run the real website and APIs locally; loads .env.local and uses configured services."""
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.parse import urlsplit

from agent.dashboard import DashboardHandler
from scripts.env import load_local_env


class LocalHandler(DashboardHandler, SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        SimpleHTTPRequestHandler.__init__(self, *args, directory=str(Path(__file__).resolve().parents[1] / "public"), **kwargs)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/health":
            body = json.dumps({"status": "ok", "service": "jisr-attendance-agent"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path in {"/api/session", "/api/people"}:
            self.resource = path.rsplit("/", 1)[1]
            return self.respond()
        if path.startswith("/api/"):
            return self.send_error(404)
        return SimpleHTTPRequestHandler.do_GET(self)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in {"/api/session", "/api/people"}:
            return self.send_error(404)
        self.resource = path.rsplit("/", 1)[1]
        return self.respond()

    do_DELETE = do_POST


if __name__ == "__main__":
    load_local_env()
    server = ThreadingHTTPServer(("127.0.0.1", 8765), LocalHandler)
    print("Open http://127.0.0.1:8765. Cron is not run by this development server.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

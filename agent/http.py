from http.server import BaseHTTPRequestHandler
import hmac
import json
import logging
import os

from agent.config import Settings
from agent.errors import ConfigurationError, UpstreamError
from agent.batch_service import run_scheduled as run

logger = logging.getLogger("jisr_agent")
if not logger.handlers:
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(stream_handler)
logger.setLevel(logging.INFO)
logger.propagate = False


def handle(action, authorization, *, env=None, now=None):
    env = os.environ if env is None else env
    secret = env.get("CRON_SECRET", "")
    if len(secret) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in secret):
        return 503, {"status": "not_configured", "message": "Set a random, header-safe CRON_SECRET of at least 32 characters."}
    expected = f"Bearer {secret}".encode()
    if not hmac.compare_digest((authorization or "").encode(), expected):
        return 401, {"status": "unauthorized"}
    try:
        result = run(action, Settings.from_env(env), now=now)
        logger.info("attendance action=%s status=%s reason=%s", action,
                    result["status"], result.get("reason", ""))
        return 200, result
    except ConfigurationError as error:
        logger.error("attendance action=%s configuration_failure", action)
        return 503, {"status": "not_configured", "message": str(error)}
    except UpstreamError as error:
        logger.error("attendance action=%s upstream_failure", action)
        return 502, {"status": "upstream_error", "message": str(error)}
    except Exception:
        # Never log provider responses or exception traces containing credentials.
        logger.error("attendance action=%s unexpected_failure", action)
        return 500, {"status": "error", "message": "Unexpected failure; inspect configuration and provider status."}


class CronHandler(BaseHTTPRequestHandler):
    action = ""

    def do_GET(self):
        status, body = handle(self.action, self.headers.get("Authorization"))
        encoded = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format, *args):
        # Avoid logging request paths, query strings, names or auth information.
        pass

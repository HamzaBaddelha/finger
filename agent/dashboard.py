"""Private, same-origin management API. Never stores a full Iqama number."""
from datetime import datetime, timezone
import hashlib
import hmac
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler
import json
import logging
import re
import secrets
from urllib.parse import urlsplit

from agent.config import Settings
from agent.errors import ConfigurationError, IdentityMismatch, UpstreamError

COOKIE = "jisr_session"
SESSION_SECONDS = 28800
MAX_BODY = 8192
logger = logging.getLogger("jisr_agent")
PUBLIC_FIELDS = ("id", "full_name", "email", "employee_code", "iqama_last4",
                 "connected_at", "last_check_in", "last_check_out")


class RequestError(Exception):
    pass


def public_person(person):
    return {key: person[key] for key in PUBLIC_FIELDS if key in person}


def automation_state(settings):
    try:
        settings.validate_live()
        ready = True
        message = ""
    except ConfigurationError:
        ready = False
        message = "Live automation is not configured yet. Check your server environment settings."
    if not settings.enabled:
        return {"mode": "paused", "ready": ready, "message": "Attendance automation is paused."}
    if settings.dry_run:
        return {"mode": "dry_run", "ready": ready,
                "message": "Dry run is enabled. Connected people will not receive live punches yet."}
    if settings.vercel_env != "production":
        return {"mode": "paused", "ready": False,
                "message": "Live scheduling runs only on the production deployment."}
    return {"mode": "live" if ready else "paused", "ready": ready, "message": message}


def validate_details(body):
    if not isinstance(body, dict):
        raise RequestError("Enter your name, email, Jisr employee ID and Iqama ID.")
    limits = {"full_name": 160, "email": 254, "employee_code": 80, "iqama_id": 10}
    details = {}
    for key, maximum in limits.items():
        value = body.get(key)
        if not isinstance(value, str):
            raise RequestError("All four identity fields are required.")
        value = value.strip()
        if not value or len(value) > maximum or any(ord(char) < 32 for char in value):
            raise RequestError("Enter valid values in all four identity fields.")
        details[key] = value
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", details["email"]):
        raise RequestError("Enter a valid email address recorded in Jisr.")
    if not re.fullmatch(r"[0-9]{10}", details["iqama_id"]):
        raise RequestError("Iqama ID must contain exactly 10 digits.")
    return details


def session_digest(headers, secret):
    cookie = SimpleCookie()
    try:
        cookie.load(headers.get("cookie", ""))
        value = cookie[COOKIE].value if COOKIE in cookie else ""
    except CookieError:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{40,80}", value):
        return None
    return hmac.new(secret.encode(), value.encode(), hashlib.sha256).hexdigest()


def same_origin(headers):
    try:
        origin = urlsplit(headers.get("origin", ""))
        host = headers.get("host", "").lower()
        if not host or origin.netloc.lower() != host or origin.path or origin.query or origin.fragment:
            return False
        if origin.username or origin.password:
            return False
        local = origin.hostname in {"localhost", "127.0.0.1", "[::1]", "::1"}
        return origin.scheme == "https" or (local and origin.scheme == "http")
    except ValueError:
        return False


def session_cookie(value, headers, *, delete=False):
    # Local HTTP development needs a non-Secure cookie; deployments always use it.
    host = headers.get("host", "").split(":")[0].lower()
    secure = "" if host in {"localhost", "127.0.0.1"} else "; Secure"
    return f"{COOKIE}={value}; Path=/api; HttpOnly; SameSite=Strict; Max-Age={0 if delete else SESSION_SECONDS}{secure}"


def handle_dashboard(resource, method, headers, raw_body=b"", *, env=None, registry=None, client=None):
    headers = {key.lower(): value for key, value in headers.items()}
    if method not in ({"GET", "POST", "DELETE"} if resource in {"session", "people"} else set()):
        return 405, {"status": "error", "message": "Method not allowed."}, {}
    if method != "GET" and not same_origin(headers):
        return 403, {"status": "error", "message": "Use this site's connection form to make changes."}, {}
    try:
        if len(raw_body) > MAX_BODY:
            return 413, {"status": "error", "message": "Request is too large."}, {}
        body = {}
        if method != "GET" and raw_body:
            if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                return 415, {"status": "error", "message": "JSON content is required."}, {}
            try:
                body = json.loads(raw_body)
            except (ValueError, UnicodeError):
                raise RequestError("Request contains invalid JSON.") from None
            if not isinstance(body, dict):
                raise RequestError("Request must contain a JSON object.")
        settings = Settings.from_env(env)
        settings.validate_admin_secret()
        if resource == "session" and method == "POST":
            key = body.get("access_key", "")
            if (not isinstance(key, str) or not hmac.compare_digest(key.encode(), settings.admin_secret.encode())):
                return 401, {"status": "error", "message": "The workspace access key is incorrect."}, {}
        elif session_digest(headers, settings.admin_secret) is None:
            return 401, {"status": "unauthorized", "message": "Unlock the workspace to continue."}, {}
        settings.validate_storage()
        if registry is None:
            from agent.registry import Registry
            registry = Registry(settings)
        if resource == "session" and method == "POST":
            token = secrets.token_urlsafe(32)
            registry.create_session(hmac.new(settings.admin_secret.encode(), token.encode(), hashlib.sha256).hexdigest())
            return 200, {"authenticated": True}, {"Set-Cookie": session_cookie(token, headers)}
        digest = session_digest(headers, settings.admin_secret)
        if not registry.has_session(digest):
            return 401, {"status": "unauthorized", "message": "Session expired. Unlock the workspace again."}, {}
        if resource == "session":
            if method == "DELETE":
                registry.delete_session(digest)
                return 200, {"authenticated": False}, {"Set-Cookie": session_cookie("", headers, delete=True)}
            return 200, {"authenticated": True}, {}
        if method == "GET":
            people = [public_person(person) for person in registry.list_people()]
            return 200, {"people": people, **automation_state(settings)}, {}
        if method == "DELETE":
            person_id = body.get("id", "")
            if not isinstance(person_id, str) or not re.fullmatch(r"[a-f0-9]{64}", person_id):
                raise RequestError("Select a connected person to disconnect.")
            registry.disconnect(person_id)
            return 200, {"status": "disconnected"}, {}
        details = validate_details(body)
        settings.validate_jisr()
        if client is None:
            from agent.jisr import JisrClient
            client = JisrClient(settings)
        profile = client.verify_connection(**details)
        # Only the verified, minimal profile crosses into persistent storage.
        person, created = registry.connect(profile)
        return (201 if created else 200), {
            "status": "connected" if created else "already_connected",
            "person": public_person(person), **automation_state(settings),
        }, {}
    except RequestError as error:
        return 400, {"status": "error", "message": str(error)}, {}
    except IdentityMismatch:
        return 422, {"status": "identity_mismatch", "message": "These details do not match the same active Jisr employee. Check all four fields and try again."}, {}
    except ConfigurationError as error:
        return 503, {"status": "not_configured", "message": str(error)}, {}
    except UpstreamError:
        logger.error("dashboard resource=%s upstream_failure", resource)
        return 502, {"status": "error", "message": "Could not verify or save the connection. Check Jisr and storage availability, then try again."}, {}
    except Exception:
        logger.error("dashboard resource=%s unexpected_failure", resource)
        return 500, {"status": "error", "message": "The connection could not be completed. Please try again later."}, {}


class DashboardHandler(BaseHTTPRequestHandler):
    resource = ""

    def respond(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if self.headers.get("Transfer-Encoding") or not 0 <= length <= MAX_BODY:
            status, body, extra = 413, {"status": "error", "message": "Invalid request size."}, {}
        else:
            raw = self.rfile.read(length) if length else b""
            status, body, extra = handle_dashboard(self.resource, self.command, dict(self.headers), raw)
        encoded = json.dumps(body).encode()
        self.send_response(status)
        for key, value in {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store",
                           "X-Content-Type-Options": "nosniff", "Content-Length": str(len(encoded)), **extra}.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(encoded)

    do_GET = respond
    do_POST = respond
    do_DELETE = respond

    def log_message(self, format, *args):
        pass

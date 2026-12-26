import hashlib
import json

from agent.errors import UpstreamError
from agent.transport import JsonTransport


class RedisStore:
    def __init__(self, settings, transport=None):
        self.settings = settings
        self.transport = transport or JsonTransport()

    def command(self, *args):
        response = self.transport.request("POST", self.settings.redis_url,
            headers={"Authorization": f"Bearer {self.settings.redis_token}"}, body=list(args))
        if "error" in response or "result" not in response:
            raise UpstreamError("Attendance state storage failed.")
        return response["result"]

    def key(self, kind, identifier):
        scope = f"{self.settings.jisr_base_url}|{self.settings.jisr_slug}|{identifier}"
        return f"jisr-agent:v1:{kind}:" + hashlib.sha256(scope.encode()).hexdigest()

    def claim(self, employee_code, event_id):
        # The reservation outlives the invocation and deployments. Never release
        # automatically after a network failure: Jisr may have accepted the punch.
        key = self.key("event", f"{employee_code}|{event_id}")
        result = self.command("SET", key, "reserved", "NX", "EX", 604800)
        if result not in ("OK", None):
            raise UpstreamError("Unexpected attendance reservation response.")
        return key if result == "OK" else None

    def mark_accepted(self, key, occurred_at):
        result = self.command("SET", key, json.dumps({"status": "accepted",
            "occurred_at": occurred_at.isoformat()}), "XX", "KEEPTTL")
        if result != "OK":
            raise UpstreamError("Punch submitted but recording acceptance failed; inspect Jisr.")

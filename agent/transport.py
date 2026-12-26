import json
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from agent.errors import UpstreamError


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class JsonTransport:
    """No retries or redirects: a timed-out write may already have succeeded."""

    def __init__(self, timeout=5):
        self.timeout = timeout
        self.opener = build_opener(NoRedirects())

    def request(self, method, url, headers=None, body=None):
        encoded = None if body is None else json.dumps(body).encode("utf-8")
        request_headers = {"Accept": "application/json"}
        if encoded is not None:
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})
        req = Request(url, data=encoded, headers=request_headers, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                if not 200 <= response.status < 300:
                    raise UpstreamError("Upstream returned an unexpected status.")
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise UpstreamError("Upstream response exceeded the size limit.")
                result = json.loads(raw)
        except HTTPError as error:
            status = error.code
            error.close()
            raise UpstreamError(f"Upstream HTTP {status}; inspect the provider before retrying.") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise UpstreamError("Upstream request failed or returned invalid JSON; outcome may be unknown.") from None
        if not isinstance(result, dict):
            raise UpstreamError("Upstream response must be a JSON object.")
        return result

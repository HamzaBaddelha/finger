"""Jisr Open API adapter, based on the public OpenAPI specification.

Attendance creation is a device/source import, not a mobile clock-in endpoint.
Live configuration must confirm Jisr approval for this software source and use
the terminal serial assigned to it. HTTP success means queued, not processed.
"""

from __future__ import annotations

from datetime import datetime
import time
import unicodedata
from urllib.parse import urlencode

from agent.errors import ConfigurationError, UpstreamError
from agent.transport import JsonTransport


def _normalized_name(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _employee_code(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise UpstreamError("Jisr returned an invalid employee code.")
    code = str(value).strip()
    if not code:
        raise UpstreamError("Jisr returned an empty employee code.")
    return code


def _positive_integer(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise UpstreamError(f"Jisr returned invalid {field} metadata.")
    return value


class JisrClient:
    """Use tenant-scoped credentials; never log upstream bodies or tokens."""

    MAX_EMPLOYEE_PAGES = 100
    LOOKUP_BUDGET_SECONDS = 15

    def __init__(self, settings, transport=None):
        self.settings = settings
        self.transport = transport if transport is not None else JsonTransport()
        self._token: str | None = None

    def _url(self, path: str) -> str:
        return self.settings.jisr_base_url.rstrip("/") + path

    def _authenticate(self) -> str:
        response = self.transport.request(
            "POST",
            self._url("/openapi/v1/auth"),
            headers={
                "Accept": "application/json",
                "slug": self.settings.jisr_slug,
                "api-key": self.settings.jisr_api_key,
                "secret": self.settings.jisr_api_secret,
                "api-version": "1",
                "source": "open_api",
            },
        )
        if (
            not isinstance(response, dict)
            or response.get("success") is not True
            or not isinstance(response.get("data"), str)
            or not response["data"].strip()
        ):
            raise UpstreamError("Jisr authentication failed or returned an invalid response.")
        self._token = response["data"]
        return self._token

    def _headers(self) -> dict[str, str]:
        token = self._token if self._token is not None else self._authenticate()
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "slug": self.settings.jisr_slug,
            "api-version": "1",
            "Access-Token": token,
        }

    @staticmethod
    def _data(response: object) -> dict:
        if not isinstance(response, dict) or response.get("success") is not True:
            raise UpstreamError("Jisr rejected the request or returned an invalid response.")
        data = response.get("data")
        if not isinstance(data, dict):
            raise UpstreamError("Jisr returned an invalid data object.")
        return data

    def resolve_employee(self, full_name: str, employee_code: str | None = None) -> str:
        """Match an exact English/Arabic name and optional employee code.

        Inspect every active employee page, even after finding a candidate, so
        conflicting records cannot silently select the wrong employee. Employee
        codes are compared as strings without dropping leading zeros.
        """
        if not isinstance(full_name, str) or not _normalized_name(full_name):
            raise ConfigurationError("Enter your full name as stored in Jisr.")
        if employee_code is not None:
            if not isinstance(employee_code, str) or not employee_code.strip():
                raise ConfigurationError("Enter your Jisr employee number as a nonempty string.")
            employee_code = employee_code.strip()
        target = _normalized_name(full_name)
        started = time.monotonic()
        headers = self._headers()
        matches: dict[tuple[str, str], str] = {}
        page = 1
        while True:
            if page > self.MAX_EMPLOYEE_PAGES or time.monotonic() - started >= self.LOOKUP_BUDGET_SECONDS:
                raise UpstreamError("Employee lookup exceeded its limit; check API access with your Jisr administrator.")
            query = urlencode({"status": "active", "page": page, "rpp": 100})
            data = self._data(self.transport.request(
                "GET", self._url("/openapi/v1/employees") + "?" + query, headers=headers
            ))
            if time.monotonic() - started >= self.LOOKUP_BUDGET_SECONDS:
                raise UpstreamError("Employee lookup exceeded its limit; check API access with your Jisr administrator.")
            employees = data.get("employees")
            pagination = data.get("pagination")
            if not isinstance(employees, list) or not isinstance(pagination, dict):
                raise UpstreamError("Jisr returned invalid employee pagination.")
            for employee in employees:
                if not isinstance(employee, dict):
                    raise UpstreamError("Jisr returned an invalid employee record.")
                if employee.get("is_active") is False:
                    continue
                names = (employee.get("full_name_en"), employee.get("full_name_ar"))
                if any(isinstance(name, str) and _normalized_name(name) == target for name in names):
                    code = _employee_code(employee.get("code"))
                    if employee_code is not None and code != employee_code:
                        continue
                    identity = (str(employee.get("id", code)), code)
                    matches[identity] = code
                    if len(matches) > 1:
                        if employee_code is not None:
                            raise ConfigurationError("Multiple active employees match this name and employee number.")
                        raise ConfigurationError("Multiple active employees share this name; provide the employee number too.")
            current_page = _positive_integer(pagination.get("current_page"), "current page")
            total_pages = _positive_integer(pagination.get("total_pages"), "total pages")
            if current_page != page or total_pages < page:
                raise UpstreamError("Jisr returned inconsistent employee pagination.")
            if total_pages > self.MAX_EMPLOYEE_PAGES:
                raise UpstreamError("Employee lookup exceeded its limit; check API access with your Jisr administrator.")
            if page >= total_pages:
                if pagination.get("next_page") not in (None, ""):
                    raise UpstreamError("Jisr returned inconsistent employee pagination.")
                break
            if not employees:
                raise UpstreamError("Jisr returned an incomplete employee list.")
            # Construct our own next URL. Never forward credentials to a URL
            # supplied in the upstream pagination metadata.
            page += 1
        if not matches:
            if employee_code is not None:
                raise ConfigurationError("No active employee matches both this full name and employee number.")
            raise ConfigurationError("No active employee exactly matches this full name.")
        return next(iter(matches.values()))

    def submit_punch(self, employee_code: str, occurred_at: datetime, event_id: str) -> dict:
        """Queue a single event from the explicitly configured software source.

        The scheduler supplies a stable decimal source ID (YYYYMMDD01/02).
        Reusing the ID helps reconciliation; Jisr does not document guaranteed
        deduplication, so the caller must also use durable duplicate protection.
        """
        if not isinstance(occurred_at, datetime) or occurred_at.utcoffset() is None:
            raise ConfigurationError("Punch timestamps must include a timezone.")
        if not isinstance(event_id, str) or not event_id.isascii() or not event_id.isdecimal() or int(event_id) < 1:
            raise ConfigurationError("The source punch ID must be a positive decimal integer.")
        terminal = self.settings.jisr_terminal_sn
        if not isinstance(terminal, str) or not terminal.strip():
            raise ConfigurationError("Set the terminal serial assigned to this software source.")
        code = _employee_code(employee_code)
        punch_id = int(event_id)
        timestamp = occurred_at.isoformat(timespec="seconds")
        response = self.transport.request(
            "POST", self._url("/openapi/v1/attendance_logs"), headers=self._headers(),
            body={"data": [{
                "punch_time": timestamp,
                "terminal_sn": terminal.strip(),
                "id": punch_id,
                "emp_code": code,
            }]},
        )
        if not isinstance(response, dict) or response.get("success") is not True:
            raise UpstreamError("Jisr did not confirm acceptance of the punch.")
        return {
            "status": "accepted",
            "processing": "queued",
            "punch_id": punch_id,
            "occurred_at": timestamp,
        }

    def list_punches(self, *, status: str, from_time: datetime, to_time: datetime, page: int = 1) -> dict:
        """Read one processing-result page; follow pagination explicitly."""
        if status not in ("success", "failed"):
            raise ConfigurationError("Attendance status must be success or failed.")
        if (
            not isinstance(from_time, datetime) or not isinstance(to_time, datetime)
            or from_time.utcoffset() is None or to_time.utcoffset() is None
            or to_time < from_time or isinstance(page, bool) or not isinstance(page, int) or page < 1
        ):
            raise ConfigurationError("Use an ordered timezone-aware range and a positive page number.")
        query = urlencode({
            "status": status,
            "from": from_time.isoformat(timespec="seconds"),
            "to": to_time.isoformat(timespec="seconds"),
            "page": page,
            "limit": 100,
            "source_type": "open_api",
        })
        data = self._data(self.transport.request(
            "GET", self._url("/openapi/v1/attendance_logs") + "?" + query,
            headers=self._headers(),
        ))
        if not isinstance(data.get("punches"), list) or not isinstance(data.get("pagination"), dict):
            raise UpstreamError("Jisr returned invalid attendance results.")
        return data

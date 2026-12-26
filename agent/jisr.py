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

from agent.errors import ConfigurationError, IdentityMismatch, UpstreamError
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


def _email_matches(record: dict, email: str) -> bool:
    target = email.strip().casefold()
    return bool(target) and any(
        isinstance(value, str) and value.strip().casefold() == target
        for value in (record.get("email"), record.get("personal_email"))
    )


def profile_matches(record: dict, profile: dict) -> bool:
    """Recheck a saved connection against a fresh active directory record.

    The raw document number is used only while connecting and is never part of
    the saved profile. The provider UUID prevents employee-number reassignment
    from silently transferring an existing connection to another person.
    """
    if not isinstance(record, dict) or not isinstance(profile, dict) or record.get("is_active") is not True:
        return False
    required = ("full_name", "email", "employee_code", "employee_uuid")
    if any(not isinstance(profile.get(key), str) or not profile[key].strip() for key in required):
        return False
    if not isinstance(record.get("id"), str) or record["id"] != profile["employee_uuid"]:
        return False
    try:
        if _employee_code(record.get("code")) != profile["employee_code"]:
            return False
    except UpstreamError:
        return False
    target = _normalized_name(profile["full_name"])
    names = (record.get("full_name_en"), record.get("full_name_ar"))
    return (any(isinstance(name, str) and _normalized_name(name) == target for name in names)
            and _email_matches(record, profile["email"]))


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

    def list_active_employees(self) -> list[dict]:
        """Fetch a complete, bounded directory once for connection or cron work."""
        started = time.monotonic()
        headers = self._headers()
        active = []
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
                if employee.get("is_active") is True:
                    active.append(employee)
            current_page = _positive_integer(pagination.get("current_page"), "current page")
            total_pages = pagination.get("total_pages")
            if type(total_pages) is int and total_pages == 0 and page == 1 and not employees:
                if current_page != page or pagination.get("next_page") not in (None, ""):
                    raise UpstreamError("Jisr returned inconsistent employee pagination.")
                break
            total_pages = _positive_integer(total_pages, "total pages")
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
        return active

    def resolve_employee(self, full_name: str, employee_code: str | None = None) -> str:
        """Match an exact English/Arabic name and optional employee code."""
        if not isinstance(full_name, str) or not _normalized_name(full_name):
            raise ConfigurationError("Enter your full name as stored in Jisr.")
        if employee_code is not None:
            if not isinstance(employee_code, str) or not employee_code.strip():
                raise ConfigurationError("Enter your Jisr employee number as a nonempty string.")
            employee_code = employee_code.strip()
        target = _normalized_name(full_name)
        matches: dict[tuple[str, str], str] = {}
        for employee in self.list_active_employees():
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
        if not matches:
            if employee_code is not None:
                raise ConfigurationError("No active employee matches both this full name and employee number.")
            raise ConfigurationError("No active employee exactly matches this full name.")
        return next(iter(matches.values()))

    def verify_connection(self, full_name: str, email: str, employee_code: str, iqama_id: str) -> dict:
        """Require all four submitted values to match one active employee."""
        mismatch = "Details do not match one active Jisr employee. Check the information and try again."
        if any(not isinstance(value, str) or not value.strip()
               for value in (full_name, email, employee_code, iqama_id)):
            raise IdentityMismatch(mismatch)
        full_name, email, employee_code, iqama_id = (
            full_name.strip(), email.strip().casefold(), employee_code.strip(), iqama_id.strip()
        )
        matches = {}
        for employee in self.list_active_employees():
            employee_uuid = employee.get("id")
            if not isinstance(employee_uuid, str) or not employee_uuid.strip():
                continue
            candidate = {"full_name": full_name, "email": email,
                         "employee_code": employee_code, "employee_uuid": employee_uuid}
            if not profile_matches(employee, candidate):
                continue
            document = employee.get("document_number")
            if not isinstance(document, str) or document.strip() != iqama_id:
                continue
            canonical_name = next(name for name in (
                employee.get("full_name_en"), employee.get("full_name_ar")
            ) if isinstance(name, str) and _normalized_name(name) == _normalized_name(full_name))
            matches[(employee_uuid, employee_code)] = {
                "full_name": " ".join(canonical_name.split()),
                "email": email,
                "employee_code": employee_code,
                "employee_uuid": employee_uuid,
                "iqama_last4": iqama_id[-4:],
            }
        if len(matches) != 1:
            raise IdentityMismatch(mismatch)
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

    def submit_punches(self, events: list[dict]) -> dict:
        """Queue at most 100 reserved events in one request, without retries."""
        if not isinstance(events, list) or not 1 <= len(events) <= 100:
            raise ConfigurationError("Submit between 1 and 100 attendance events per batch.")
        terminal = self.settings.jisr_terminal_sn
        if not isinstance(terminal, str) or not terminal.strip():
            raise ConfigurationError("Set the terminal serial assigned to this software source.")
        punches = []
        ids = set()
        for event in events:
            if not isinstance(event, dict):
                raise ConfigurationError("Each attendance event must be an object.")
            code = event.get("employee_code")
            punch_id = event.get("punch_id")
            timestamp = event.get("occurred_at")
            if not isinstance(code, str) or not code.strip():
                raise ConfigurationError("Attendance events require a string employee code.")
            if isinstance(punch_id, bool) or not isinstance(punch_id, int) or punch_id < 1:
                raise ConfigurationError("Attendance events require a positive integer punch ID.")
            if punch_id in ids:
                raise ConfigurationError("Attendance events must have distinct source punch IDs.")
            if not isinstance(timestamp, str):
                raise ConfigurationError("Attendance events require timezone-aware ISO timestamps.")
            try:
                occurred_at = datetime.fromisoformat(timestamp)
            except ValueError:
                raise ConfigurationError("Attendance events require timezone-aware ISO timestamps.") from None
            if occurred_at.utcoffset() is None:
                raise ConfigurationError("Attendance events require timezone-aware ISO timestamps.")
            ids.add(punch_id)
            punches.append({"emp_code": code.strip(), "punch_time": occurred_at.isoformat(timespec="seconds"),
                            "terminal_sn": terminal.strip(), "id": punch_id})
        response = self.transport.request(
            "POST", self._url("/openapi/v1/attendance_logs"), headers=self._headers(),
            body={"data": punches},
        )
        if not isinstance(response, dict) or response.get("success") is not True:
            raise UpstreamError("Jisr did not confirm acceptance of the attendance batch.")
        return {"status": "accepted", "processing": "queued", "count": len(punches)}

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

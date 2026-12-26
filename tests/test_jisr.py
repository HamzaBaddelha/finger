import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from agent.errors import ConfigurationError, UpstreamError
from agent.jisr import JisrClient


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, headers=None, body=None):
        self.calls.append((method, url, headers, body))
        if not self.responses:
            raise AssertionError("Unexpected request")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


AUTH = {"success": True, "data": "test-token"}


def employee_page(employees, page=1, pages=1):
    return {"success": True, "data": {
        "employees": employees,
        "pagination": {"current_page": page, "total_pages": pages, "next_page": page + 1 if page < pages else None},
    }}


def employee(code="00199", name="Example Employee", identity="employee-1", **extra):
    return {"id": identity, "code": code, "full_name_en": name, "is_active": True, **extra}


class JisrTests(unittest.TestCase):
    def setUp(self):
        self.settings = SimpleNamespace(
            jisr_base_url="https://api.jisr.net.sa/api/",
            jisr_slug="example", jisr_api_key="test-key", jisr_api_secret="test-secret",
            jisr_terminal_sn="assigned-software-source",
        )

    def test_auth_headers_and_paginated_unique_name_resolution(self):
        transport = FakeTransport(AUTH,
            employee_page([employee("1", "Someone Else")], page=1, pages=2),
            employee_page([employee()], page=2, pages=2))
        result = JisrClient(self.settings, transport).resolve_employee("  example   EMPLOYEE ")
        self.assertEqual(result, "00199")
        auth = transport.calls[0]
        self.assertEqual(auth[1], "https://api.jisr.net.sa/api/openapi/v1/auth")
        self.assertEqual(auth[2]["api-key"], "test-key")
        self.assertEqual(auth[2]["secret"], "test-secret")
        self.assertNotIn("Authorization", transport.calls[1][2])
        self.assertEqual(transport.calls[1][2]["Access-Token"], "test-token")
        self.assertNotIn("api-key", transport.calls[1][2])
        self.assertEqual(parse_qs(urlsplit(transport.calls[2][1]).query)["page"], ["2"])

    def test_arabic_name_and_numeric_employee_code(self):
        transport = FakeTransport(AUTH, employee_page([employee(199, full_name_ar="محمد أحمد")]))
        self.assertEqual(JisrClient(self.settings, transport).resolve_employee("محمد أحمد"), "199")

    def test_duplicate_on_later_page_is_rejected(self):
        transport = FakeTransport(AUTH,
            employee_page([employee()], page=1, pages=2),
            employee_page([employee("200", identity="employee-2")], page=2, pages=2))
        with self.assertRaises(ConfigurationError):
            JisrClient(self.settings, transport).resolve_employee("Example Employee")

    def test_employee_number_disambiguates_duplicate_names_across_pages(self):
        transport = FakeTransport(AUTH,
            employee_page([employee("00200", identity="employee-2")], page=1, pages=2),
            employee_page([employee()], page=2, pages=2))
        result = JisrClient(self.settings, transport).resolve_employee(" example  EMPLOYEE ", "00199")
        self.assertEqual(result, "00199")
        self.assertEqual(len(transport.calls), 3)

    def test_code_filter_retains_name_match_requirement(self):
        for name, code in [("Wrong Employee", "00199"), ("Example Employee", "00999")]:
            with self.subTest(name=name, code=code):
                transport = FakeTransport(AUTH, employee_page([employee()]))
                with self.assertRaises(ConfigurationError):
                    JisrClient(self.settings, transport).resolve_employee(name, code)

    def test_employee_number_preserves_leading_zeros_and_case(self):
        for actual, expected in [(199, "00199"), ("00199", "199"), ("ABC-19", "abc-19")]:
            with self.subTest(actual=actual, expected=expected):
                transport = FakeTransport(AUTH, employee_page([employee(actual)]))
                with self.assertRaises(ConfigurationError):
                    JisrClient(self.settings, transport).resolve_employee("Example Employee", expected)

    def test_duplicate_matching_name_and_code_is_rejected(self):
        transport = FakeTransport(AUTH,
            employee_page([employee()], page=1, pages=2),
            employee_page([employee(identity="different-uuid")], page=2, pages=2))
        with self.assertRaises(ConfigurationError):
            JisrClient(self.settings, transport).resolve_employee("Example Employee", "00199")

    def test_code_filter_checks_remaining_pages_after_a_match(self):
        transport = FakeTransport(AUTH,
            employee_page([employee()], page=1, pages=2),
            employee_page([employee("00200", identity="employee-2")], page=2, pages=2))
        result = JisrClient(self.settings, transport).resolve_employee("Example Employee", "00199")
        self.assertEqual(result, "00199")
        self.assertEqual(len(transport.calls), 3)

    def test_invalid_employee_number_is_rejected_before_network(self):
        for code in ("", "   ", 199, True):
            with self.subTest(code=code):
                transport = FakeTransport()
                with self.assertRaises(ConfigurationError):
                    JisrClient(self.settings, transport).resolve_employee("Example Employee", code)
                self.assertEqual(transport.calls, [])

    def test_inactive_and_partial_name_do_not_match(self):
        for record, name in [(employee(is_active=False), "Example Employee"), (employee(), "Example")]:
            with self.subTest(record=record, name=name):
                transport = FakeTransport(AUTH, employee_page([record]))
                with self.assertRaises(ConfigurationError):
                    JisrClient(self.settings, transport).resolve_employee(name)

    def test_incomplete_or_inconsistent_pages_fail_closed(self):
        cases = [
            {"success": True, "data": {"employees": [employee()]}},
            employee_page([], page=1, pages=2),
            employee_page([employee()], page=2, pages=2),
        ]
        for response in cases:
            with self.subTest(response=response):
                with self.assertRaises(UpstreamError):
                    JisrClient(self.settings, FakeTransport(AUTH, response)).resolve_employee("Example Employee")

    def test_untrusted_pagination_url_is_never_followed(self):
        first = employee_page([employee("1", "Other Person")], page=1, pages=2)
        first["data"]["pagination"]["next_page"] = "https://attacker.invalid/?page=2"
        transport = FakeTransport(AUTH, first, employee_page([employee()], page=2, pages=2))
        JisrClient(self.settings, transport).resolve_employee("Example Employee")
        self.assertEqual(urlsplit(transport.calls[2][1]).hostname, "api.jisr.net.sa")

    def test_page_cap_and_deadline_fail_closed(self):
        transport = FakeTransport(AUTH, employee_page([employee()], page=1, pages=2))
        client = JisrClient(self.settings, transport)
        client.MAX_EMPLOYEE_PAGES = 1
        with self.assertRaises(UpstreamError):
            client.resolve_employee("Example Employee")
        with patch("agent.jisr.time.monotonic", side_effect=[0, 15]):
            with self.assertRaises(UpstreamError):
                JisrClient(self.settings, FakeTransport(AUTH)).resolve_employee("Example Employee")

    def test_lookup_deadline_is_checked_after_a_slow_final_page(self):
        transport = FakeTransport(AUTH, employee_page([employee()]))
        with patch("agent.jisr.time.monotonic", side_effect=[0, 0, 15]):
            with self.assertRaises(UpstreamError):
                JisrClient(self.settings, transport).resolve_employee("Example Employee")

    def test_auth_rejection_does_not_leak_upstream_body(self):
        transport = FakeTransport({"success": False, "error": "test-secret"})
        with self.assertRaises(UpstreamError) as raised:
            JisrClient(self.settings, transport).resolve_employee("Example Employee")
        self.assertNotIn("test-secret", str(raised.exception))
        self.assertEqual(len(transport.calls), 1)

    def test_submit_uses_actual_aware_time_and_string_code_and_reports_queued(self):
        transport = FakeTransport(AUTH, {"success": True, "data": None, "message": "Creating punches on processing"})
        result = JisrClient(self.settings, transport).submit_punch("00199", datetime(2026, 12, 26, 6, 30, 17, tzinfo=timezone.utc), "2026122601")
        punch = transport.calls[1][3]["data"][0]
        self.assertEqual(punch, {"emp_code": "00199", "punch_time": "2026-12-26T06:30:17+00:00", "id": 2026122601, "terminal_sn": "assigned-software-source"})
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["processing"], "queued")
        self.assertNotIn("check_in", punch)

    def test_submit_requires_terminal_aware_time_and_decimal_source_id(self):
        for timestamp, event_id, terminal in [
            (datetime(2026, 12, 26), "2026122601", "assigned"),
            (datetime.now(timezone.utc), "random-id", "assigned"),
            (datetime.now(timezone.utc), "2026122601", ""),
        ]:
            with self.subTest(timestamp=timestamp, event_id=event_id, terminal=terminal):
                self.settings.jisr_terminal_sn = terminal
                transport = FakeTransport()
                with self.assertRaises(ConfigurationError):
                    JisrClient(self.settings, transport).submit_punch("199", timestamp, event_id)
                self.assertEqual(transport.calls, [])

    def test_write_rejection_is_not_retried(self):
        transport = FakeTransport(AUTH, {"success": False, "error": "secret internal details"})
        with self.assertRaises(UpstreamError) as raised:
            JisrClient(self.settings, transport).submit_punch("199", datetime.now(timezone.utc), "2026122601")
        self.assertEqual(len(transport.calls), 2)
        self.assertNotIn("secret internal details", str(raised.exception))

    def test_success_field_must_be_boolean_true(self):
        for response in ({"success": "true", "data": "test-token"}, {"success": 1, "data": "test-token"}):
            with self.subTest(response=response):
                with self.assertRaises(UpstreamError):
                    JisrClient(self.settings, FakeTransport(response)).resolve_employee("Example Employee")
                with self.assertRaises(UpstreamError):
                    JisrClient(self.settings, FakeTransport(AUTH, response)).submit_punch("199", datetime.now(timezone.utc), "2026122601")

    def test_list_reads_processing_status_and_filters_source(self):
        transport = FakeTransport(AUTH, {"success": True, "data": {"punches": [{"employee_code": "199", "clocking_id": 2026122601}], "pagination": {"next_page": None}}})
        result = JisrClient(self.settings, transport).list_punches(status="success", from_time=datetime(2026, 12, 26, tzinfo=timezone.utc), to_time=datetime(2026, 12, 27, tzinfo=timezone.utc))
        self.assertEqual(result["punches"][0]["clocking_id"], 2026122601)
        params = parse_qs(urlsplit(transport.calls[1][1]).query)
        self.assertEqual(params["status"], ["success"])
        self.assertEqual(params["source_type"], ["open_api"])

    def test_invalid_list_range_is_rejected_before_network(self):
        for start, end, page in [
            ("2026-12-26", datetime.now(timezone.utc), 1),
            (datetime(2026, 12, 26), datetime.now(timezone.utc), 1),
            (datetime(2026, 12, 27, tzinfo=timezone.utc), datetime(2026, 12, 26, tzinfo=timezone.utc), 1),
            (datetime.now(timezone.utc), datetime.now(timezone.utc), True),
        ]:
            with self.subTest(start=start, end=end, page=page):
                transport = FakeTransport()
                with self.assertRaises(ConfigurationError):
                    JisrClient(self.settings, transport).list_punches(status="success", from_time=start, to_time=end, page=page)
                self.assertEqual(transport.calls, [])


if __name__ == "__main__":
    unittest.main()

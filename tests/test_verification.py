from datetime import date, timedelta
import unittest
from unittest.mock import patch

from agent.errors import UpstreamError
from scripts.verify_attendance import verify


DAY = date(2026, 12, 26)
SOURCE = "assigned-software-source"


def punch(event=2026122601, code="00199", terminal=SOURCE, **extra):
    return {"clocking_id": event, "employee_code": code, "terminal_sn": terminal, **extra}


def page(punches=(), current=1, total=1, next_page=None):
    return {"punches": list(punches), "pagination": {
        "current_page": current, "total_pages": total, "next_page": next_page,
    }}


class FakeClient:
    def __init__(self, pages=None):
        self.pages = pages or {}
        self.calls = []

    def list_punches(self, **kwargs):
        self.calls.append(kwargs)
        return self.pages.get((kwargs["status"], kwargs["page"]), page())


class VerificationTests(unittest.TestCase):
    def test_saved_counter_ids_are_used_instead_of_legacy_date_ids(self):
        client = FakeClient({("success", 1): page([punch(42), punch()]),
                             ("failed", 1): page([punch(43)])})
        self.assertEqual(verify(client, "00199", DAY, SOURCE,
                                event_ids={"42": "check_in", "43": "check_out"}),
                         {"check_in": "success", "check_out": "failed"})

    def test_no_saved_events_does_not_query_jisr(self):
        client = FakeClient()
        self.assertEqual(verify(client, "00199", DAY, SOURCE, event_ids={}),
                         {"check_in": "not_submitted", "check_out": "not_submitted"})
        self.assertEqual(client.calls, [])

    def test_success_and_failed_results_for_expected_source(self):
        client = FakeClient({("success", 1): page([punch()]),
                             ("failed", 1): page([punch(2026122602)])})
        self.assertEqual(verify(client, "00199", DAY, SOURCE), {
            "check_in": "success", "check_out": "failed",
        })
        first = client.calls[0]
        self.assertEqual(first["from_time"].date(), DAY)
        self.assertEqual(first["from_time"].utcoffset(), timedelta(hours=3))
        self.assertEqual(first["to_time"] - first["from_time"], timedelta(days=1, seconds=-1))

    def test_pagination_is_followed_for_both_statuses(self):
        client = FakeClient({
            ("success", 1): page([punch(code="someone-else")], total=2, next_page=2),
            ("success", 2): page([punch()], current=2, total=2),
            ("failed", 1): page([punch(code="someone-else")], total=2, next_page=2),
            ("failed", 2): page([punch(2026122602)], current=2, total=2),
        })
        self.assertEqual(verify(client, "00199", DAY, SOURCE), {
            "check_in": "success", "check_out": "failed",
        })
        self.assertEqual([(x["status"], x["page"]) for x in client.calls],
                         [("success", 1), ("success", 2), ("failed", 1), ("failed", 2)])

    def test_empty_results_are_inconclusive(self):
        client = FakeClient({("success", 1): page(total=0), ("failed", 1): page(total=0)})
        self.assertEqual(verify(client, "00199", DAY, SOURCE), {
            "check_in": "not_found_or_pending", "check_out": "not_found_or_pending",
        })

    def test_matching_uses_clocking_id_and_employee_code(self):
        client = FakeClient({("success", 1): page([
            punch(code="different-employee"),
            punch(event=55, id=2026122601),
            punch(event="2026122602"),
        ])})
        self.assertEqual(verify(client, "00199", DAY, SOURCE), {
            "check_in": "not_found_or_pending", "check_out": "success",
        })

    def test_numeric_employee_code_matches_its_string_representation(self):
        client = FakeClient({("success", 1): page([punch(code=199)])})
        self.assertEqual(verify(client, "199", DAY, SOURCE)["check_in"], "success")

    def test_employee_leading_zeroes_are_not_silently_removed(self):
        client = FakeClient({("success", 1): page([punch(code=199)])})
        self.assertEqual(verify(client, "00199", DAY, SOURCE)["check_in"], "not_found_or_pending")

    def test_other_source_is_ignored_even_if_ids_match(self):
        client = FakeClient({("success", 1): page([punch(terminal="other-terminal")])})
        self.assertEqual(verify(client, "00199", DAY, SOURCE)["check_in"], "not_found_or_pending")

    def test_missing_source_is_reported_as_unverified(self):
        client = FakeClient({("success", 1): page([punch(terminal=None)])})
        self.assertEqual(verify(client, "00199", DAY, SOURCE)["check_in"], "success_source_unverified")

    def test_unconfigured_source_cannot_report_definitive_success(self):
        client = FakeClient({("success", 1): page([punch()])})
        self.assertEqual(verify(client, "00199", DAY)["check_in"], "success_source_unverified")

    def test_conflicting_processing_results_are_not_reported_as_success(self):
        client = FakeClient({("success", 1): page([punch()]), ("failed", 1): page([punch()])})
        self.assertEqual(verify(client, "00199", DAY, SOURCE)["check_in"], "conflicting_results")

    def test_incomplete_middle_page_fails(self):
        client = FakeClient({("success", 1): page(total=2, next_page=2)})
        with self.assertRaises(UpstreamError):
            verify(client, "00199", DAY, SOURCE)

    def test_inconsistent_pagination_fails(self):
        for invalid in (page(current=True), page(total=True), page(current=2),
                        page(next_page=2)):
            with self.subTest(pagination=invalid["pagination"]):
                with self.assertRaises(UpstreamError):
                    verify(FakeClient({("success", 1): invalid}), "00199", DAY, SOURCE)

    def test_invalid_record_fails(self):
        with self.assertRaises(UpstreamError):
            verify(FakeClient({("success", 1): page([None])}), "00199", DAY, SOURCE)

    def test_time_limit_stops_before_another_request(self):
        client = FakeClient()
        with patch("scripts.verify_attendance.clock.monotonic", side_effect=[0, 46]):
            with self.assertRaises(UpstreamError):
                verify(client, "00199", DAY, SOURCE)
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()

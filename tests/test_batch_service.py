"""Batch scheduler tests use a deterministic in-memory reservation fake."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import threading
import unittest
from unittest.mock import Mock

from agent.batch_service import run_scheduled
from agent.config import Settings
from agent.errors import ConfigurationError, UpstreamError
from agent.schedule import RIYADH


NOW = datetime(2026, 12, 26, 9, 30, tzinfo=RIYADH)


def settings(**overrides):
    return replace(Settings(dry_run=False, cron_secret="cron-" + "c" * 40,
        jisr_slug="example", jisr_api_key="key", jisr_api_secret="secret",
        jisr_terminal_sn="software-source", software_source_confirmed=True,
        redis_url="https://example.upstash.io", redis_token="token", vercel_env="production"), **overrides)


def person(code="00199", **overrides):
    return {"id": hashlib.sha256(code.encode()).hexdigest(), "full_name": "Example Employee " + code,
            "email": f"person{code}@example.com", "employee_code": code,
            "employee_uuid": "uuid-" + code, "iqama_last4": "6789",
            "connected_at": "2026-12-26T09:00:00+03:00", **overrides}


def record(profile, **overrides):
    return {"id": profile["employee_uuid"], "code": profile["employee_code"],
            "full_name_en": profile["full_name"], "email": profile["email"],
            "is_active": True, **overrides}


class FakeRegistry:
    def __init__(self, people):
        self.people = people
        self.reservations = {}
        self.marked = []
        self.list_calls = 0
        self.reserve_calls = 0
        self.counter = 0
        self.lock = threading.Lock()

    def list_people(self):
        self.list_calls += 1
        return list(self.people)

    def reserve_punches(self, people, action, local):
        self.reserve_calls += 1
        events = []
        with self.lock:
            for p in people:
                key = (p["id"], action, local.date())
                if key in self.reservations:
                    continue
                self.counter += 1
                event = {"person_id": p["id"], "employee_code": p["employee_code"],
                         "punch_id": self.counter, "occurred_at": local.isoformat(timespec="seconds")}
                self.reservations[key] = "reserved"
                events.append(event)
        return events

    def mark_people(self, people, action, status, at):
        self.marked.extend((p["id"], action, status) for p in people)

    def mark_results(self, events, action, status, at):
        self.marked.extend((event["person_id"], action, status) for event in events)


class BatchServiceTests(unittest.TestCase):
    def setUp(self):
        self.people = [person(), person("00200")]
        self.registry = FakeRegistry(self.people)
        self.client = Mock()
        self.client.list_active_employees.return_value = [record(p) for p in self.people]

    def run_job(self, action="check_in", config=None, now=NOW):
        return run_scheduled(action, config or settings(), now=now,
                             client=self.client, registry=self.registry)

    def test_all_connected_people_use_one_directory_and_one_batch_post(self):
        result = self.run_job()
        self.assertEqual((result["status"], result["submitted"]), ("accepted", 2))
        self.client.list_active_employees.assert_called_once()
        self.client.submit_punches.assert_called_once()
        events = self.client.submit_punches.call_args.args[0]
        self.assertEqual([e["employee_code"] for e in events], ["00199", "00200"])
        self.assertEqual(len({e["punch_id"] for e in events}), 2)
        self.assertTrue(all(e["occurred_at"] == NOW.isoformat() for e in events))
        self.assertTrue(all(item[2] == "accepted" for item in self.registry.marked))

    def test_per_person_mismatch_does_not_prevent_other_verified_people(self):
        self.client.list_active_employees.return_value[1]["email"] = "changed@example.com"
        result = self.run_job()
        self.assertEqual((result["submitted"], result["blocked"]), (1, 1))
        events = self.client.submit_punches.call_args.args[0]
        self.assertEqual([e["employee_code"] for e in events], ["00199"])
        self.assertIn((self.people[1]["id"], "check_in", "identity_mismatch"), self.registry.marked)

    def test_inactive_reassigned_or_duplicate_matching_directory_records_block_punches(self):
        cases = [[], [record(p, is_active=False) for p in self.people],
                 [record(p, id="reassigned") for p in self.people],
                 [record(p) for p in self.people] * 2]
        for directory in cases:
            with self.subTest(directory=directory):
                self.registry = FakeRegistry(self.people)
                self.client.reset_mock()
                self.client.list_active_employees.return_value = directory
                result = self.run_job()
                self.assertEqual((result["status"], result["blocked"]), ("blocked", 2))
                self.assertEqual(self.registry.reserve_calls, 0)
                self.client.submit_punches.assert_not_called()

    def test_dry_run_marks_people_but_performs_no_provider_calls_or_reservations(self):
        result = self.run_job(config=settings(dry_run=True))
        self.assertEqual((result["status"], result["people"], result["writes_performed"]), ("dry_run", 2, False))
        self.assertEqual(self.client.mock_calls, [])
        self.assertEqual(self.registry.reservations, {})
        self.assertTrue(all(item[2] == "dry_run" for item in self.registry.marked))

    def test_unconfigured_offline_dry_run_and_empty_workspace_never_submit(self):
        result = self.run_job(config=Settings())
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(self.registry.list_calls, 0)
        self.registry.people = []
        result = self.run_job()
        self.assertEqual(result["reason"], "no_connected_people")
        self.assertEqual(self.client.mock_calls, [])

    def test_disabled_friday_preview_and_outside_window_skip_all_io(self):
        cases = [(settings(enabled=False), NOW, "disabled"),
                 (settings(), NOW + timedelta(days=6), "friday"),
                 (settings(vercel_env="preview"), NOW, "production_only"),
                 (settings(), NOW + timedelta(minutes=2), "outside_window")]
        for config, now, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(self.run_job(config=config, now=now)["reason"], reason)
        self.assertEqual(self.registry.list_calls, 0)
        self.assertEqual(self.client.mock_calls, [])

    def test_directory_or_configuration_failure_prevents_reservation_and_submission(self):
        with self.assertRaises(ConfigurationError):
            self.run_job(config=settings(software_source_confirmed=False))
        self.assertEqual(self.client.mock_calls, [])
        self.client.list_active_employees.side_effect = UpstreamError("Unavailable")
        with self.assertRaises(UpstreamError):
            self.run_job()
        self.assertEqual(self.registry.reserve_calls, 0)
        self.client.submit_punches.assert_not_called()

    def test_unknown_write_outcome_keeps_reservations_and_never_retries(self):
        self.client.submit_punches.side_effect = UpstreamError("Unknown outcome")
        with self.assertRaises(UpstreamError):
            self.run_job()
        self.assertEqual(len(self.registry.reservations), 2)
        self.assertTrue(all(item[2] == "unknown" for item in self.registry.marked))
        self.assertEqual(self.run_job()["status"], "duplicate_suppressed")
        self.client.submit_punches.assert_called_once()

    def test_status_save_failure_also_retains_reservations(self):
        self.registry.mark_results = Mock(side_effect=UpstreamError("Storage unavailable"))
        with self.assertRaises(UpstreamError):
            self.run_job()
        self.assertEqual(self.run_job()["status"], "duplicate_suppressed")
        self.client.submit_punches.assert_called_once()

    def test_simultaneous_duplicate_runs_submit_one_batch(self):
        barrier = threading.Barrier(6)
        def invoke(_):
            barrier.wait()
            return self.run_job()
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(invoke, range(6)))
        self.assertEqual(sum(r["status"] == "accepted" for r in results), 1)
        self.assertEqual(sum(r["status"] == "duplicate_suppressed" for r in results), 5)
        self.client.submit_punches.assert_called_once()

    def test_checkout_has_distinct_reservations_and_new_source_ids(self):
        self.run_job()
        self.run_job(action="check_out", now=NOW.replace(hour=18, minute=0))
        self.assertEqual(len(self.registry.reservations), 4)
        first, second = [call.args[0] for call in self.client.submit_punches.call_args_list]
        self.assertTrue({e["punch_id"] for e in first}.isdisjoint(e["punch_id"] for e in second))


if __name__ == "__main__":
    unittest.main()

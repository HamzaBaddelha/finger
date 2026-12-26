from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from agent.errors import ConfigurationError, UpstreamError
from agent.registry import (
    CONNECT, EVENT_TTL, MARK_PEOPLE, MARK_RESULTS, MAX_PEOPLE, Registry,
    RESERVE, SESSION_TTL,
)
from agent.schedule import RIYADH


NOW = datetime(2026, 12, 26, 9, 30, tzinfo=RIYADH)


def settings(**extra):
    values = dict(jisr_base_url="https://api.jisr.net", jisr_slug="example",
        jisr_terminal_sn="software-source", redis_url="https://db.upstash.io",
        redis_token="test-secret")
    values.update(extra)
    return SimpleNamespace(**values)


def identity(code="0042"):
    return {"full_name": "Example Employee", "email": "employee@example.test",
        "employee_code": code, "employee_uuid": "employee-" + code, "iqama_last4": "4321"}


def person(registry, code="0042", **extra):
    value = dict(identity(code), id=registry.person_id(code), connected_at=NOW.isoformat())
    value.update(extra)
    return value


def event(registry, code="0042", punch_id=1):
    return {"person_id": registry.person_id(code), "employee_code": code,
        "punch_id": punch_id, "occurred_at": NOW.isoformat(timespec="seconds")}


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.transport = Mock()
        self.registry = Registry(settings(), self.transport)

    def respond(self, value):
        self.transport.request.return_value = {"result": value}

    def command(self):
        return self.transport.request.call_args.kwargs["body"]

    def test_list_returns_only_allowed_fields_and_preserves_zeroes(self):
        stored = person(self.registry, iqama_id="2000004321", unknown_private="secret")
        self.respond([stored["id"], json.dumps(stored)])
        result = self.registry.list_people()
        self.assertEqual(result[0]["employee_code"], "0042")
        self.assertEqual(result[0]["iqama_last4"], "4321")
        self.assertNotIn("iqama_id", result[0])
        self.assertNotIn("unknown_private", result[0])
        self.assertEqual(self.command(), ["HGETALL", self.registry.people_key])

    def test_list_rejects_malformed_or_inconsistent_profiles(self):
        record = person(self.registry)
        cases = [None, {}, ["odd"], [record["id"], "not-json"],
            ["a" * 64, json.dumps(record)], [record["id"], json.dumps({**record, "connected_at": "yesterday"})],
            [record["id"], json.dumps({**record, "iqama_last4": "private-number"})],
            [record["id"], json.dumps({**record, "last_check_in": {"status": "secret", "at": NOW.isoformat()}})]]
        for response in cases:
            with self.subTest(response=response):
                self.respond(response)
                with self.assertRaises(UpstreamError):
                    self.registry.list_people()

    def test_empty_registry_is_valid(self):
        self.respond([])
        self.assertEqual(self.registry.list_people(), [])

    def test_connect_drops_raw_iqama_and_returns_server_confirmation(self):
        stored = person(self.registry)
        self.respond([1, json.dumps(stored)])
        result, created = self.registry.connect({**identity(), "iqama_id": "2000004321"})
        self.assertTrue(created)
        self.assertEqual(result, stored)
        command = self.command()
        self.assertEqual(command[:4], ["EVAL", CONNECT, 1, self.registry.people_key])
        payload = json.loads(command[4])
        self.assertNotIn("iqama_id", payload)
        self.assertNotIn("2000004321", command[4])
        self.assertEqual(payload["iqama_last4"], "4321")
        self.assertEqual(command[5], MAX_PEOPLE)

    def test_reconnect_keeps_original_connection_time_and_history(self):
        stored = person(self.registry, last_check_in={"status": "accepted", "at": NOW.isoformat(), "punch_id": 17})
        self.respond([0, json.dumps(stored)])
        result, created = self.registry.connect(identity())
        self.assertFalse(created)
        self.assertEqual(result["connected_at"], stored["connected_at"])
        self.assertEqual(result["last_check_in"], stored["last_check_in"])

    def test_reconnect_rejects_employee_uuid_reassignment(self):
        self.respond([-3, ""])
        with self.assertRaisesRegex(ConfigurationError, "Disconnect the previous employee"):
            self.registry.connect(identity())

    def test_registry_limit_and_failed_save_are_not_success(self):
        self.respond([-1, ""])
        with self.assertRaises(ConfigurationError):
            self.registry.connect(identity())
        for result in ([True, json.dumps(person(self.registry))], [-2, ""], [],
                       [1, "{}"], [1, json.dumps(person(self.registry, email="other@example.test"))]):
            with self.subTest(result=result):
                self.respond(result)
                with self.assertRaises(UpstreamError):
                    self.registry.connect(identity())

    def test_invalid_verified_profile_never_reaches_redis(self):
        for profile in ({}, identity() | {"employee_code": ""}, identity() | {"employee_uuid": ""},
                        identity() | {"iqama_last4": "12345"}, identity() | {"email": "x\ny"}):
            with self.subTest(profile=profile), self.assertRaises(ConfigurationError):
                self.registry.connect(profile)
        self.transport.request.assert_not_called()

    def test_person_ids_are_stable_and_tenant_scoped(self):
        first = self.registry.person_id("0042")
        self.assertEqual(first, self.registry.person_id("0042"))
        self.assertNotEqual(first, self.registry.person_id("42"))
        self.assertNotEqual(first, Registry(settings(jisr_slug="other")).person_id("0042"))
        self.assertEqual(len(first), 64)

    def test_disconnect_only_deletes_registry_entry(self):
        self.respond(1)
        self.assertTrue(self.registry.disconnect(self.registry.person_id("0042")))
        self.assertEqual(self.command(), ["HDEL", self.registry.people_key, self.registry.person_id("0042")])
        self.respond(0)
        self.assertFalse(self.registry.disconnect(self.registry.person_id("0042")))
        self.respond(True)
        with self.assertRaises(UpstreamError):
            self.registry.disconnect(self.registry.person_id("0042"))

    def test_sessions_store_digest_only_with_eight_hour_expiry(self):
        digest = "a" * 64
        self.respond("OK")
        self.registry.create_session(digest)
        self.assertEqual(self.command(), ["SET", self.registry.key("session", digest), "1", "EX", SESSION_TTL])
        self.assertNotIn(digest, json.dumps(self.command()))
        self.respond("1")
        self.assertTrue(self.registry.has_session(digest))
        self.respond(None)
        self.assertFalse(self.registry.has_session(digest))
        self.respond(1)
        self.registry.delete_session(digest)
        self.assertEqual(self.command(), ["DEL", self.registry.key("session", digest)])

    def test_invalid_session_input_is_rejected_before_storage(self):
        for value in ("raw-session-token", "A" * 64, None):
            for method in (self.registry.create_session, self.registry.has_session, self.registry.delete_session):
                with self.subTest(value=value, method=method.__name__), self.assertRaises(ConfigurationError):
                    method(value)
        self.transport.request.assert_not_called()

    def test_get_event_reads_allocated_source_id_without_private_fields(self):
        self.respond(json.dumps({"status": "accepted", "punch_id": 37,
            "occurred_at": NOW.isoformat(), "private": "not returned"}))
        result = self.registry.get_event("0042", "check_in", NOW.date())
        self.assertEqual(result, {"status": "accepted", "punch_id": 37, "occurred_at": NOW.isoformat()})
        self.assertEqual(self.command(), ["GET", self.registry.key("event", "0042|2026122601")])

    def test_get_event_supports_previous_single_employee_records(self):
        self.respond("reserved")
        self.assertEqual(self.registry.get_event("0042", "check_in", NOW.date()),
            {"status": "reserved", "punch_id": 2026122601})
        self.respond(json.dumps({"status": "accepted", "occurred_at": NOW.isoformat()}))
        self.assertEqual(self.registry.get_event("0042", "check_out", NOW.date())["punch_id"], 2026122602)
        self.respond(None)
        self.assertIsNone(self.registry.get_event("0042", "check_in", NOW.date()))

    def test_get_event_rejects_invalid_record_and_date(self):
        for result in ("invalid", "[]", '{"status":"accepted","punch_id":true}'):
            self.respond(result)
            with self.assertRaises(UpstreamError):
                self.registry.get_event("0042", "check_in", NOW.date())
        with self.assertRaises(ConfigurationError):
            self.registry.get_event("0042", "check_in", NOW)

    def test_session_storage_errors_fail_closed(self):
        for method, response in ((self.registry.create_session, None), (self.registry.has_session, "unexpected"),
                                 (self.registry.delete_session, True)):
            self.respond(response)
            with self.assertRaises(UpstreamError):
                method("a" * 64)

    def test_batch_reservations_use_one_call_and_legacy_duplicate_keys(self):
        people = [person(self.registry), person(self.registry, "0043")]
        events = [event(self.registry), event(self.registry, "0043", 2)]
        self.respond([json.dumps(item) for item in events])
        self.assertEqual(self.registry.reserve_punches(people, "check_in", NOW), events)
        self.transport.request.assert_called_once()
        command = self.command()
        self.assertEqual(command[:4], ["EVAL", RESERVE, 4, self.registry.people_key])
        self.assertEqual(command[4], self.registry.key("source_counter", "software-source"))
        self.assertEqual(command[5:7], [self.registry.key("event", "0042|2026122601"), self.registry.key("event", "0043|2026122601")])
        self.assertEqual(command[-1], EVENT_TTL)
        self.assertEqual(command[-2], NOW.isoformat(timespec="seconds"))

    def test_batch_can_skip_duplicate_or_disconnected_people(self):
        people = [person(self.registry), person(self.registry, "0043")]
        expected = event(self.registry, "0043", 7)
        self.respond([json.dumps(expected)])
        self.assertEqual(self.registry.reserve_punches(people, "check_in", NOW), [expected])
        self.respond([])
        self.assertEqual(self.registry.reserve_punches(people, "check_in", NOW), [])

    def test_invalid_reservation_results_never_pass_to_sender(self):
        original = event(self.registry)
        cases = [{}, ["registry_error"], [json.dumps(original | {"employee_code": "someone-else"})],
            [json.dumps(original | {"punch_id": True})], [json.dumps(original | {"punch_id": 0})],
            [json.dumps(original | {"occurred_at": "yesterday"})],
            [json.dumps(original), json.dumps(original)]]
        for result in cases:
            with self.subTest(result=result):
                self.respond(result)
                with self.assertRaises(UpstreamError):
                    self.registry.reserve_punches([person(self.registry)], "check_in", NOW)

    def test_invalid_or_duplicate_batches_do_not_touch_storage(self):
        p = person(self.registry)
        for people, action, when in (([p, p], "check_in", NOW), ([p] * 101, "check_in", NOW),
                ([p], "unknown", NOW), ([p], "check_in", datetime(2026, 12, 26))):
            with self.subTest(action=action, count=len(people)), self.assertRaises(ConfigurationError):
                self.registry.reserve_punches(people, action, when)
        self.assertEqual(self.registry.reserve_punches([], "check_in", NOW), [])
        self.transport.request.assert_not_called()

    def test_mark_results_uses_existing_event_keys_and_single_script(self):
        events = [event(self.registry)]
        self.respond(1)
        self.registry.mark_results(events, "check_in", "accepted", NOW)
        command = self.command()
        self.assertEqual(command[:5], ["EVAL", MARK_RESULTS, 2, self.registry.people_key,
            self.registry.key("event", "0042|2026122601")])
        self.assertEqual(json.loads(command[5]), events)
        self.assertEqual(command[6:], ["check_in", "accepted", NOW.isoformat(timespec="seconds")])
        self.assertIn("'XX', 'KEEPTTL'", MARK_RESULTS)
        self.assertNotIn("'DEL'", MARK_RESULTS)

    def test_failed_result_recording_keeps_unknown_reservations(self):
        self.respond(-1)
        with self.assertRaises(UpstreamError):
            self.registry.mark_results([event(self.registry)], "check_in", "unknown", NOW)
        self.transport.request.assert_called_once()

    def test_mark_people_does_not_allocate_or_release_event_ids(self):
        self.respond(1)
        self.registry.mark_people([person(self.registry)], "check_in", "identity_mismatch", NOW)
        command = self.command()
        self.assertEqual(command[:4], ["EVAL", MARK_PEOPLE, 1, self.registry.people_key])
        self.assertEqual(json.loads(command[4]), [person(self.registry)])
        self.assertNotIn("INCR", MARK_PEOPLE)
        self.assertNotIn("'SET'", MARK_PEOPLE)
        self.respond(0)
        self.registry.mark_people([person(self.registry)], "check_in", "dry_run", NOW)

    def test_empty_status_batches_make_no_request(self):
        self.registry.mark_people([], "check_in", "dry_run", NOW)
        self.registry.mark_results([], "check_in", "accepted", NOW)
        self.transport.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()

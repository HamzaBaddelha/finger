"""Optional execution tests for the exact Redis Lua scripts.

Development-only dependencies: fakeredis[lua]. Install into .validation and add
that folder to PYTHONPATH to run these tests; no Redis server or network is used.
Validated with fakeredis 2.42.0 and lupa 2.9. The normal runtime remains stdlib-only.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import threading
from types import SimpleNamespace
import unittest

try:
    from fakeredis import FakeRedis, FakeServer
    from lupa import LuaRuntime
except ImportError:
    FakeRedis = FakeServer = LuaRuntime = None

from agent.errors import ConfigurationError, UpstreamError
from agent.registry import EVENT_TTL, Registry, SESSION_TTL
from agent.schedule import RIYADH


NOW = datetime(2026, 12, 26, 9, 30, tzinfo=RIYADH)


def settings():
    return SimpleNamespace(jisr_base_url="https://api.jisr.net", jisr_slug="test-tenant",
        jisr_terminal_sn="test-software-source", redis_url="https://test.upstash.io",
        redis_token="fake-test-token")


def profile(code="0042", **extra):
    return {"full_name": "Test Employee " + code, "email": f"employee{code}@example.test",
        "employee_code": code, "employee_uuid": "uuid-" + code, "iqama_last4": "4321", **extra}


class RedisTransport:
    def __init__(self, redis):
        self.redis = redis

    def request(self, method, url, headers=None, body=None):
        # Read RESP directly to match the Upstash REST wire result. redis-py's
        # higher-level callbacks otherwise turn SET's "OK" into True and
        # HGETALL's alternating array into a dict, unlike our HTTP transport.
        connection = self.redis.connection_pool.get_connection()
        try:
            connection.send_command(*body)
            return {"result": connection.read_response()}
        finally:
            self.redis.connection_pool.release(connection)


@unittest.skipUnless(FakeRedis is not None and LuaRuntime is not None,
                     "Optional fakeredis[lua] development dependency is unavailable")
class RegistryLuaTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.redis = FakeRedis(server=self.server, decode_responses=True, protocol=2)
        self.registry = Registry(settings(), RedisTransport(self.redis))
        self.addCleanup(self.redis.close)

    def connect(self, code="0042", **extra):
        return self.registry.connect(profile(code, **extra))[0]

    def test_actual_lua_enforces_atomic_capacity_under_concurrent_connects(self):
        def connect_number(number):
            client = FakeRedis(server=self.server, decode_responses=True, protocol=2)
            registry = Registry(settings(), RedisTransport(client))
            try:
                return registry.connect(profile(f"{number:04d}"))[1]
            except ConfigurationError:
                return False
            finally:
                client.close()

        with ThreadPoolExecutor(max_workers=8) as executor:
            connected = list(executor.map(connect_number, range(120)))
        self.assertEqual(sum(connected), 100)
        self.assertEqual(len(self.registry.list_people()), 100)
        self.assertEqual(self.redis.hlen(self.registry.people_key), 100)

    def test_concurrent_instances_reserve_each_person_once_with_unique_source_ids(self):
        people = [self.connect(), self.connect("0043")]
        barrier = threading.Barrier(8)

        def reserve(_):
            client = FakeRedis(server=self.server, decode_responses=True, protocol=2)
            registry = Registry(settings(), RedisTransport(client))
            try:
                barrier.wait()
                return registry.reserve_punches(people, "check_in", NOW)
            finally:
                client.close()

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(reserve, range(8)))
        self.assertEqual(sum(bool(result) for result in results), 1)
        events = [event for result in results for event in result]
        self.assertEqual({event["employee_code"] for event in events}, {"0042", "0043"})
        self.assertEqual({event["punch_id"] for event in events}, {1, 2})
        checkout = self.registry.reserve_punches(people, "check_out", NOW.replace(hour=18, minute=0))
        self.assertEqual({event["punch_id"] for event in checkout}, {3, 4})
        counter_key = self.registry.key("source_counter", settings().jisr_terminal_sn)
        self.assertEqual(self.redis.get(counter_key), "4")
        self.assertEqual(self.redis.ttl(counter_key), -1)

    def test_mark_results_preserves_ttl_and_stores_correlatable_source_id(self):
        person = self.connect()
        events = self.registry.reserve_punches([person], "check_in", NOW)
        event_key = self.registry.key("event", "0042|2026122601")
        before = self.redis.ttl(event_key)
        self.assertGreaterEqual(before, EVENT_TTL - 1)
        self.registry.mark_results(events, "check_in", "accepted", NOW)
        after = self.redis.ttl(event_key)
        self.assertGreaterEqual(after, before - 2)
        self.assertLessEqual(after, before)
        saved = self.registry.list_people()[0]
        self.assertEqual(saved["last_check_in"], {"status": "accepted", "at": NOW.isoformat(), "punch_id": 1})
        self.assertEqual(self.registry.get_event("0042", "check_in", NOW.date()),
            {"status": "accepted", "punch_id": 1, "occurred_at": NOW.isoformat()})
        self.assertEqual(self.registry.reserve_punches([saved], "check_in", NOW), [])

    def test_disconnected_people_are_not_resurrected_by_result_or_status_updates(self):
        person = self.connect()
        events = self.registry.reserve_punches([person], "check_in", NOW)
        self.assertTrue(self.registry.disconnect(person["id"]))
        self.registry.mark_results(events, "check_in", "accepted", NOW)
        self.registry.mark_people([person], "check_out", "identity_mismatch", NOW)
        self.assertEqual(self.registry.list_people(), [])
        self.assertEqual(self.registry.get_event("0042", "check_in", NOW.date())["status"], "accepted")

    def test_remove_or_changed_identity_between_lookup_and_reservation_is_skipped(self):
        removed = self.connect()
        changed = self.connect("0043")
        self.registry.disconnect(removed["id"])
        self.connect("0043", email="updated@example.test")
        self.assertEqual(self.registry.reserve_punches([removed, changed], "check_in", NOW), [])
        self.assertFalse(self.redis.exists(self.registry.key("source_counter", settings().jisr_terminal_sn)))
        self.registry.mark_people([removed, changed], "check_in", "identity_mismatch", NOW)
        self.assertNotIn("last_check_in", self.registry.list_people()[0])

    def test_uuid_reassignment_requires_disconnect_and_old_result_cannot_transfer(self):
        person = self.connect()
        events = self.registry.reserve_punches([person], "check_in", NOW)
        with self.assertRaisesRegex(ConfigurationError, "Disconnect the previous"):
            self.connect(employee_uuid="replacement-uuid")
        self.assertEqual(self.registry.list_people()[0]["employee_uuid"], person["employee_uuid"])
        self.registry.disconnect(person["id"])
        replacement = self.connect(employee_uuid="replacement-uuid")
        self.registry.mark_results(events, "check_in", "accepted", NOW)
        saved = self.registry.list_people()[0]
        self.assertEqual(saved["employee_uuid"], "replacement-uuid")
        self.assertNotIn("last_check_in", saved)
        self.assertEqual(self.registry.reserve_punches([replacement], "check_in", NOW), [])

    def test_reconnect_updates_verified_details_and_preserves_history(self):
        first = self.connect()
        events = self.registry.reserve_punches([first], "check_in", NOW)
        self.registry.mark_results(events, "check_in", "accepted", NOW)
        updated, created = self.registry.connect(profile(email="updated@example.test"))
        self.assertFalse(created)
        self.assertEqual(updated["email"], "updated@example.test")
        self.assertEqual(updated["connected_at"], first["connected_at"])
        self.assertEqual(updated["last_check_in"]["punch_id"], 1)

    def test_unknown_result_retains_duplicate_protection(self):
        person = self.connect()
        events = self.registry.reserve_punches([person], "check_in", NOW)
        self.registry.mark_results(events, "check_in", "unknown", NOW)
        self.assertEqual(self.registry.reserve_punches([person], "check_in", NOW), [])
        self.assertEqual(self.registry.get_event("0042", "check_in", NOW.date())["status"], "unknown")

    def test_legacy_reservation_prevents_new_source_allocation(self):
        person = self.connect()
        event_key = self.registry.key("event", "0042|2026122601")
        self.redis.set(event_key, "reserved", ex=EVENT_TTL)
        self.assertEqual(self.registry.reserve_punches([person], "check_in", NOW), [])
        self.assertEqual(self.registry.get_event("0042", "check_in", NOW.date()),
            {"status": "reserved", "punch_id": 2026122601})

    def test_invalid_registry_record_prevents_partial_reservations(self):
        people = [self.connect(), self.connect("0043")]
        self.redis.hset(self.registry.people_key, people[1]["id"], "not-json")
        with self.assertRaises(UpstreamError):
            self.registry.reserve_punches(people, "check_in", NOW)
        self.assertFalse(self.redis.exists(self.registry.key("event", "0042|2026122601")))
        self.assertFalse(self.redis.exists(self.registry.key("source_counter", settings().jisr_terminal_sn)))

    def test_invalid_result_record_prevents_partial_status_updates(self):
        people = [self.connect(), self.connect("0043")]
        events = self.registry.reserve_punches(people, "check_in", NOW)
        second_key = self.registry.key("event", "0043|2026122601")
        self.redis.set(second_key, "not-json", ex=EVENT_TTL)
        with self.assertRaises(UpstreamError):
            self.registry.mark_results(events, "check_in", "accepted", NOW)
        first_record = json.loads(self.redis.get(self.registry.key("event", "0042|2026122601")))
        self.assertEqual(first_record["status"], "reserved")
        self.assertTrue(all("last_check_in" not in p for p in self.registry.list_people()))

    def test_session_lifecycle_uses_expiring_digests(self):
        digest = "a" * 64
        self.registry.create_session(digest)
        self.assertTrue(self.registry.has_session(digest))
        ttl = self.redis.ttl(self.registry.key("session", digest))
        self.assertGreaterEqual(ttl, SESSION_TTL - 1)
        self.assertLessEqual(ttl, SESSION_TTL)
        self.registry.delete_session(digest)
        self.assertFalse(self.registry.has_session(digest))

    def test_raw_iqama_is_never_saved_even_if_extra_input_is_supplied(self):
        person, _ = self.registry.connect(profile(iqama_id="2000004321"))
        stored = self.redis.hget(self.registry.people_key, person["id"])
        self.assertNotIn("2000004321", stored)
        self.assertNotIn("iqama_id", json.loads(stored))
        self.assertEqual(json.loads(stored)["iqama_last4"], "4321")


if __name__ == "__main__":
    unittest.main()

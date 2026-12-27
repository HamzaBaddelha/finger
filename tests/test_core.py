"""Offline behavior tests for scheduling, authorization and duplicate suppression."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
import threading
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError

from agent.config import Settings
from agent.errors import ConfigurationError, UpstreamError
from agent.http import handle
from agent.schedule import RIYADH, decision, source_event_id
from agent.service import run
from agent.storage import RedisStore
from agent.transport import JsonTransport, NoRedirects


SATURDAY = datetime(2026, 12, 26, 9, 30, tzinfo=RIYADH)
SECRET = "test-secret-" + "a" * 32


def live_settings(**overrides):
    return replace(Settings(
        full_name="Test Employee", employee_code="0042", cron_secret=SECRET,
        dry_run=False, jisr_slug="example", jisr_api_key="key",
        jisr_api_secret="secret", jisr_terminal_sn="assigned-software-source",
        software_source_confirmed=True, redis_url="https://db.upstash.io",
        redis_token="redis-secret", vercel_env="production",
    ), **overrides)


class AtomicStore:
    """A shared durable-store fake with an atomic claim boundary."""
    def __init__(self):
        self.events = {}
        self.lock = threading.Lock()

    def claim(self, code, event_id):
        key = f"{code}:{event_id}"
        with self.lock:
            if key in self.events:
                return None
            self.events[key] = "reserved"
            return key

    def mark_accepted(self, key, timestamp):
        self.events[key] = "accepted"


def matched_client():
    client = Mock()
    client.resolve_employee.return_value = "0042"
    return client


class ScheduleTests(unittest.TestCase):
    def test_entire_week_utc_conversion_for_both_actions(self):
        for day in range(7):
            for action, hour, minute in (("check_in", 6, 30), ("check_out", 15, 0)):
                now = datetime(2026, 12, 26, hour, minute, tzinfo=timezone.utc) + timedelta(days=day)
                with self.subTest(day=now.date(), action=action):
                    reason, local = decision(action, now)
                    self.assertEqual(reason, "friday" if now.weekday() == 4 else None)
                    self.assertEqual(local.hour, 9 if action == "check_in" else 18)
                    self.assertEqual(local.minute, 30 if action == "check_in" else 0)
                    self.assertEqual(local.utcoffset(), timedelta(hours=3))

    def test_window_never_runs_early_or_at_two_minute_boundary(self):
        for seconds, expected in ((-0.001, "outside_window"), (0, None),
                                  (119.999, None), (120, "outside_window")):
            with self.subTest(seconds=seconds):
                self.assertEqual(decision("check_in", SATURDAY + timedelta(seconds=seconds))[0], expected)

    def test_day_off_uses_riyadh_calendar(self):
        reason, _ = decision("check_in", SATURDAY.astimezone(timezone.utc),
                             frozenset({date(2026, 12, 26)}))
        self.assertEqual(reason, "day_off")

    def test_naive_time_and_unknown_action_rejected(self):
        with self.assertRaises(ValueError):
            decision("check_in", datetime(2026, 12, 26, 9, 30))
        with self.assertRaises(ValueError):
            decision("arbitrary", SATURDAY)

    def test_event_ids_are_stable_and_different_by_day_and_action(self):
        self.assertEqual(source_event_id("check_in", SATURDAY),
                         source_event_id("check_in", SATURDAY + timedelta(seconds=90)))
        self.assertNotEqual(source_event_id("check_in", SATURDAY), source_event_id("check_out", SATURDAY))
        self.assertNotEqual(source_event_id("check_in", SATURDAY),
                            source_event_id("check_in", SATURDAY + timedelta(days=1)))
        self.assertTrue(source_event_id("check_in", SATURDAY).isdecimal())


class ConfigurationTests(unittest.TestCase):
    def test_default_jisr_endpoint_uses_official_spec_server_and_allows_tenant_overrides(self):
        expected = "https://apis.jisr.net/api"
        self.assertEqual(Settings().jisr_base_url, expected)
        self.assertEqual(Settings.from_env({}).jisr_base_url, expected)
        for url in (expected, "https://api.jisr.net.sa/api", "https://api.jisr.net"):
            with self.subTest(url=url):
                settings = Settings.from_env({
                    "JISR_BASE_URL": url + "/", "JISR_SLUG": "example",
                    "JISR_API_KEY": "test-key", "JISR_API_SECRET": "test-secret",
                })
                self.assertEqual(settings.jisr_base_url, url)
                settings.validate_jisr()

    def test_empty_environment_defaults_to_dry_run(self):
        settings = Settings.from_env({})
        self.assertTrue(settings.dry_run)
        self.assertFalse(settings.software_source_confirmed)

    def test_config_parses_dates_and_strict_booleans(self):
        settings = Settings.from_env({"DRY_RUN": "False", "AGENT_ENABLED": " TRUE ",
                                     "SKIP_DATES": "2026-12-26, 2027-01-02"})
        self.assertFalse(settings.dry_run)
        self.assertEqual(settings.skip_dates, frozenset({date(2026, 12, 26), date(2027, 1, 2)}))
        for env in ({"DRY_RUN": "0"}, {"SKIP_DATES": "2026-02-30"}):
            with self.subTest(env=env), self.assertRaises(ConfigurationError):
                Settings.from_env(env)

    def test_live_requires_credentials_source_and_storage(self):
        for overrides in ({"jisr_api_key": ""},
                          {"software_source_confirmed": False}, {"jisr_terminal_sn": ""},
                          {"redis_token": ""}):
            with self.subTest(overrides=overrides), self.assertRaises(ConfigurationError):
                live_settings(**overrides).validate_live()
        live_settings().validate_live()
        live_settings(full_name="", employee_code="").validate_live()

    def test_employee_number_remains_a_string_with_leading_zeros(self):
        settings = Settings.from_env({"EMPLOYEE_FULL_NAME": " Test Employee ",
                                      "JISR_EMPLOYEE_CODE": " 0042 "})
        settings.validate_identity()
        self.assertEqual(settings.full_name, "Test Employee")
        self.assertEqual(settings.employee_code, "0042")

    def test_live_preflight_also_requires_valid_cron_secret(self):
        for secret in ("", "short", "a" * 31 + " ", "é" * 32):
            with self.subTest(secret=repr(secret)), self.assertRaises(ConfigurationError):
                live_settings(cron_secret=secret).validate_live()

    def test_credential_destinations_are_restricted(self):
        for url in ("http://api.jisr.net", "https://api.jisr.net.attacker.example",
                    "https://user@api.jisr.net", "https://api.jisr.net?secret=x"):
            with self.subTest(url=url), self.assertRaises(ConfigurationError):
                live_settings(jisr_base_url=url).validate_live()
        for url in ("http://db.upstash.io", "https://db.upstash.io.attacker.example",
                    "https://user:pass@db.upstash.io", "https://db.upstash.io/path",
                    "https://db.upstash.io?token=x", "https://db.upstash.io#fragment"):
            with self.subTest(url=url), self.assertRaises(ConfigurationError):
                live_settings(redis_url=url).validate_live()

    def test_malformed_storage_url_is_a_configuration_error(self):
        for url in ("https://db.upstash.io:bad", "https://[broken"):
            with self.subTest(url=url), self.assertRaises(ConfigurationError):
                live_settings(redis_url=url).validate_live()

    def test_marketplace_redis_pair_is_used_when_canonical_pair_is_absent_or_empty(self):
        marketplace = {"KV_REST_API_URL": "https://marketplace.upstash.io/",
                       "KV_REST_API_TOKEN": "marketplace-test-token"}
        for canonical in ({}, {"UPSTASH_REDIS_REST_URL": "", "UPSTASH_REDIS_REST_TOKEN": ""}):
            with self.subTest(canonical=canonical):
                settings = Settings.from_env(marketplace | canonical)
                settings.validate_storage()
                self.assertEqual(settings.redis_url, "https://marketplace.upstash.io")
                self.assertEqual(settings.redis_token, "marketplace-test-token")
                self.assertNotIn("marketplace-test-token", repr(settings))

    def test_explicit_upstash_pair_takes_precedence_over_marketplace(self):
        settings = Settings.from_env({
            "UPSTASH_REDIS_REST_URL": "https://canonical.upstash.io/",
            "UPSTASH_REDIS_REST_TOKEN": "canonical-test-token",
            "KV_REST_API_URL": "https://marketplace.upstash.io",
            "KV_REST_API_TOKEN": "marketplace-test-token",
        })
        settings.validate_storage()
        self.assertEqual(settings.redis_url, "https://canonical.upstash.io")
        self.assertEqual(settings.redis_token, "canonical-test-token")

    def test_partial_canonical_redis_pair_never_borrows_from_marketplace(self):
        marketplace = {"KV_REST_API_URL": "https://marketplace.upstash.io",
                       "KV_REST_API_TOKEN": "marketplace-test-token"}
        for canonical in (
            {"UPSTASH_REDIS_REST_URL": "https://canonical.upstash.io"},
            {"UPSTASH_REDIS_REST_TOKEN": "canonical-test-token"},
            {"UPSTASH_REDIS_REST_URL": "https://canonical.upstash.io", "UPSTASH_REDIS_REST_TOKEN": ""},
            {"UPSTASH_REDIS_REST_URL": "", "UPSTASH_REDIS_REST_TOKEN": "canonical-test-token"},
        ):
            with self.subTest(canonical=canonical):
                settings = Settings.from_env(marketplace | canonical)
                with self.assertRaises(ConfigurationError):
                    settings.validate_storage()
                self.assertEqual(settings.redis_url, canonical.get("UPSTASH_REDIS_REST_URL", ""))
                self.assertEqual(settings.redis_token, canonical.get("UPSTASH_REDIS_REST_TOKEN", ""))

    def test_partial_marketplace_redis_pair_is_rejected(self):
        for env in ({"KV_REST_API_URL": "https://marketplace.upstash.io"},
                    {"KV_REST_API_TOKEN": "marketplace-test-token"}):
            with self.subTest(env=env):
                with self.assertRaises(ConfigurationError):
                    Settings.from_env(env).validate_storage()

    def test_read_only_marketplace_token_is_never_selected(self):
        env = {"KV_REST_API_URL": "https://marketplace.upstash.io",
               "KV_REST_API_READ_ONLY_TOKEN": "read-only-test-token"}
        settings = Settings.from_env(env)
        self.assertEqual(settings.redis_token, "")
        with self.assertRaises(ConfigurationError):
            settings.validate_storage()
        settings = Settings.from_env(env | {"KV_REST_API_TOKEN": "write-test-token"})
        settings.validate_storage()
        self.assertEqual(settings.redis_token, "write-test-token")

    def test_header_injection_rejected_and_secrets_hidden_from_repr(self):
        with self.assertRaises(ConfigurationError):
            live_settings(jisr_api_key="key\nInjected: value").validate_live()
        settings = live_settings(jisr_api_key="super-private-api-key",
                                 jisr_api_secret="super-private-api-secret",
                                 redis_token="super-private-redis-token")
        for secret in (settings.cron_secret, settings.jisr_api_key,
                       settings.jisr_api_secret, settings.redis_token):
            self.assertNotIn(secret, repr(settings))


class ServiceTests(unittest.TestCase):
    def test_dry_run_never_touches_client_or_storage(self):
        client, store = Mock(), Mock()
        result = run("check_in", Settings(), now=SATURDAY, client=client, store=store)
        self.assertEqual(result["status"], "dry_run")
        self.assertFalse(result["writes_performed"])
        self.assertEqual(client.mock_calls, [])
        self.assertEqual(store.mock_calls, [])

    def test_preview_disabled_offday_and_late_requests_have_no_external_calls(self):
        cases = [
            (live_settings(vercel_env="preview"), SATURDAY, "production_only"),
            (live_settings(enabled=False), SATURDAY, "disabled"),
            (live_settings(), SATURDAY + timedelta(days=6), "friday"),
            (live_settings(), SATURDAY + timedelta(hours=1), "outside_window"),
        ]
        for settings, now, reason in cases:
            with self.subTest(reason=reason):
                client, store = Mock(), Mock()
                result = run("check_in", settings, now=now, client=client, store=store)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(client.mock_calls + store.mock_calls, [])

    def test_invalid_live_configuration_prevents_all_external_calls(self):
        client, store = Mock(), Mock()
        with self.assertRaises(ConfigurationError):
            run("check_in", live_settings(software_source_confirmed=False),
                now=SATURDAY, client=client, store=store)
        self.assertEqual(client.mock_calls + store.mock_calls, [])

    def test_late_invocation_keeps_actual_invocation_timestamp(self):
        client, store = matched_client(), AtomicStore()
        now = SATURDAY + timedelta(seconds=42)
        result = run("check_in", live_settings(), now=now, client=client, store=store)
        self.assertEqual(result["status"], "accepted")
        client.submit_punch.assert_called_once_with("0042", now, "2026122601")
        self.assertEqual(result["occurred_at"], now.isoformat())

    def test_name_and_number_are_verified_for_each_live_action(self):
        client, store = matched_client(), AtomicStore()
        settings = live_settings()
        run("check_in", settings, now=SATURDAY, client=client, store=store)
        run("check_out", settings, now=SATURDAY.replace(hour=18, minute=0), client=client, store=store)
        self.assertEqual(client.resolve_employee.call_args_list,
                         [call("Test Employee", "0042"), call("Test Employee", "0042")])
        self.assertEqual(client.submit_punch.call_count, 2)

    def test_missing_name_or_number_prevents_all_external_calls(self):
        for override in ({"full_name": ""}, {"employee_code": ""}):
            with self.subTest(override=override):
                client, store = Mock(), Mock()
                with self.assertRaises(ConfigurationError):
                    run("check_in", live_settings(**override), now=SATURDAY,
                        client=client, store=store)
                self.assertEqual(client.mock_calls + store.mock_calls, [])

    def test_mismatched_identity_is_never_reserved_or_submitted(self):
        for returned in ("42", "0043", "", None, 42):
            with self.subTest(returned=returned):
                client, store = matched_client(), Mock()
                client.resolve_employee.return_value = returned
                with self.assertRaises(ConfigurationError):
                    run("check_in", live_settings(), now=SATURDAY, client=client, store=store)
                client.resolve_employee.assert_called_once_with("Test Employee", "0042")
                client.submit_punch.assert_not_called()
                self.assertEqual(store.mock_calls, [])

    def test_identity_lookup_failure_prevents_reservation_and_submission(self):
        client, store = matched_client(), Mock()
        client.resolve_employee.side_effect = ConfigurationError("Name and employee number do not match.")
        with self.assertRaises(ConfigurationError):
            run("check_in", live_settings(), now=SATURDAY, client=client, store=store)
        client.submit_punch.assert_not_called()
        self.assertEqual(store.mock_calls, [])

    def test_concurrent_duplicate_delivery_submits_only_once(self):
        client, store = matched_client(), AtomicStore()
        barrier = threading.Barrier(8)
        def invoke(_):
            barrier.wait()
            return run("check_in", live_settings(), now=SATURDAY, client=client, store=store)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(invoke, range(8)))
        self.assertEqual(sum(r["status"] == "accepted" for r in results), 1)
        self.assertEqual(sum(r["status"] == "duplicate_suppressed" for r in results), 7)
        client.submit_punch.assert_called_once()

    def test_ambiguous_network_failure_keeps_reservation_and_never_retries(self):
        client, store = matched_client(), AtomicStore()
        client.submit_punch.side_effect = UpstreamError("Unknown outcome")
        with self.assertRaises(UpstreamError):
            run("check_in", live_settings(), now=SATURDAY, client=client, store=store)
        result = run("check_in", live_settings(), now=SATURDAY, client=client, store=store)
        self.assertEqual(result["status"], "duplicate_suppressed")
        self.assertEqual(list(store.events.values()), ["reserved"])
        client.submit_punch.assert_called_once()

    def test_storage_failure_prevents_submission(self):
        client, store = matched_client(), Mock()
        store.claim.side_effect = UpstreamError("Unavailable")
        with self.assertRaises(UpstreamError):
            run("check_in", live_settings(), now=SATURDAY, client=client, store=store)
        client.submit_punch.assert_not_called()

    def test_failure_to_record_acceptance_does_not_release_reservation(self):
        client, store = matched_client(), AtomicStore()
        store.mark_accepted = Mock(side_effect=UpstreamError("Unavailable"))
        with self.assertRaises(UpstreamError):
            run("check_in", live_settings(), now=SATURDAY, client=client, store=store)
        result = run("check_in", live_settings(), now=SATURDAY, client=client, store=store)
        self.assertEqual(result["status"], "duplicate_suppressed")
        client.submit_punch.assert_called_once()


class HttpTests(unittest.TestCase):
    def test_missing_or_invalid_server_secret_fails_closed(self):
        for secret in ("", "short", " " * 32, "é" * 32, "a" * 31 + "\n"):
            with self.subTest(secret=repr(secret)), patch("agent.http.run") as runner:
                status, _ = handle("check_in", "Bearer " + secret, env={"CRON_SECRET": secret})
                self.assertEqual(status, 503)
                runner.assert_not_called()

    def test_wrong_missing_and_nonascii_authorization_fails_closed(self):
        for authorization in (None, "", "Bearer wrong", "Basic " + SECRET, "Bearer é"):
            with self.subTest(authorization=authorization), patch("agent.http.run") as runner:
                status, body = handle("check_in", authorization, env={"CRON_SECRET": SECRET})
                self.assertEqual(status, 401)
                self.assertEqual(body["status"], "unauthorized")
                runner.assert_not_called()

    def test_valid_secret_allows_offline_dry_run(self):
        status, body = handle("check_in", "Bearer " + SECRET,
                              env={"CRON_SECRET": SECRET}, now=SATURDAY)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "dry_run")

    def test_provider_errors_map_to_failure_without_exception_secrets(self):
        for error, expected in ((ConfigurationError("Missing config"), 503),
                                (UpstreamError("Provider unavailable"), 502),
                                (RuntimeError("super-private-token"), 500)):
            with self.subTest(error=type(error).__name__), patch("agent.http.run", side_effect=error):
                status, body = handle("check_in", "Bearer " + SECRET, env={"CRON_SECRET": SECRET})
                self.assertEqual(status, expected)
                self.assertNotIn("super-private-token", json.dumps(body))


class RedisTests(unittest.TestCase):
    def test_claim_is_atomic_set_if_absent_with_seven_day_expiry(self):
        transport = Mock()
        transport.request.return_value = {"result": "OK"}
        settings = live_settings()
        store = RedisStore(settings, transport)
        key = store.claim("0042", "2026122601")
        transport.request.assert_called_once_with("POST", settings.redis_url,
            headers={"Authorization": "Bearer redis-secret"},
            body=["SET", key, "reserved", "NX", "EX", 604800])
        self.assertNotIn("0042", key)
        transport.request.return_value = {"result": None}
        self.assertIsNone(store.claim("0042", "2026122601"))

    def test_storage_errors_and_unexpected_results_fail_closed(self):
        for response in ({"error": "Sensitive upstream detail"}, {}, {"result": "unexpected"}):
            with self.subTest(response=response):
                transport = Mock()
                transport.request.return_value = response
                with self.assertRaises(UpstreamError) as context:
                    RedisStore(live_settings(), transport).claim("0042", "2026122601")
                self.assertNotIn("Sensitive upstream detail", str(context.exception))

    def test_event_reservation_keys_are_tenant_and_employee_scoped(self):
        store = RedisStore(live_settings(), Mock())
        other = RedisStore(live_settings(jisr_slug="another"), Mock())
        identifier = "0042|2026122601"
        self.assertNotEqual(store.key("event", identifier), other.key("event", identifier))
        self.assertNotEqual(store.key("event", identifier), store.key("event", "42|2026122601"))

    def test_acceptance_update_preserves_reservation_expiry(self):
        transport = Mock()
        transport.request.return_value = {"result": "OK"}
        RedisStore(live_settings(), transport).mark_accepted("event-key", SATURDAY)
        body = transport.request.call_args.kwargs["body"]
        self.assertEqual(body[:2], ["SET", "event-key"])
        self.assertEqual(body[-2:], ["XX", "KEEPTTL"])
        self.assertEqual(json.loads(body[2])["status"], "accepted")


class TransportTests(unittest.TestCase):
    def test_redirect_handler_refuses_to_forward_credentials(self):
        self.assertIsNone(NoRedirects().redirect_request(None, None, 302, "Found", {}, "https://other.example"))

    def test_network_failure_is_not_retried_and_does_not_leak_url(self):
        transport = JsonTransport()
        transport.opener = Mock()
        transport.opener.open.side_effect = URLError("secret URL and token")
        with self.assertRaises(UpstreamError) as context:
            transport.request("POST", "https://api.jisr.net/endpoint", body={"data": []})
        transport.opener.open.assert_called_once()
        self.assertNotIn("secret URL", str(context.exception))

    def test_http_error_is_sanitized_and_not_retried(self):
        transport = JsonTransport()
        transport.opener = Mock()
        transport.opener.open.side_effect = HTTPError("https://secret.example", 429, "private", {}, BytesIO())
        with self.assertRaises(UpstreamError) as context:
            transport.request("GET", "https://api.jisr.net/endpoint")
        self.assertIn("429", str(context.exception))
        self.assertNotIn("secret.example", str(context.exception))
        transport.opener.open.assert_called_once()

    def test_invalid_or_oversized_json_is_rejected(self):
        for raw in (b"not json", b"[]", b"x" * 2_000_001):
            with self.subTest(size=len(raw)):
                transport = JsonTransport()
                response = Mock(status=200)
                response.read.return_value = raw
                transport.opener = Mock()
                transport.opener.open.return_value.__enter__ = Mock(return_value=response)
                transport.opener.open.return_value.__exit__ = Mock(return_value=False)
                with self.assertRaises(UpstreamError):
                    transport.request("GET", "https://api.jisr.net/endpoint")

    def test_request_uses_json_body_and_bounded_timeout(self):
        transport = JsonTransport(timeout=5)
        response = Mock(status=201)
        response.read.return_value = b'{"success": true}'
        transport.opener = Mock()
        transport.opener.open.return_value.__enter__ = Mock(return_value=response)
        transport.opener.open.return_value.__exit__ = Mock(return_value=False)
        result = transport.request("POST", "https://api.jisr.net/endpoint",
                                   headers={"Access-Token": "session"}, body={"data": []})
        req = transport.opener.open.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(json.loads(req.data), {"data": []})
        self.assertEqual(req.get_header("Access-token"), "session")
        self.assertEqual(transport.opener.open.call_args.kwargs["timeout"], 5)
        self.assertEqual(result, {"success": True})


if __name__ == "__main__":
    unittest.main()

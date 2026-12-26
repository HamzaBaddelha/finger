"""Management API tests: authenticated verification precedes persistence."""
import hashlib
import json
import unittest
from unittest.mock import Mock

from agent.dashboard import MAX_BODY, handle_dashboard
from agent.errors import IdentityMismatch, UpstreamError


ENV = {
    "ADMIN_SECRET": "admin-key-" + "a" * 40,
    "CRON_SECRET": "cron-key-" + "c" * 40,
    "JISR_BASE_URL": "https://api.jisr.net",
    "JISR_SLUG": "example",
    "JISR_API_KEY": "fake-key",
    "JISR_API_SECRET": "fake-secret",
    "JISR_TERMINAL_SN": "software-source",
    "JISR_SOFTWARE_SOURCE_CONFIRMED": "true",
    "UPSTASH_REDIS_REST_URL": "https://example.upstash.io",
    "UPSTASH_REDIS_REST_TOKEN": "fake-storage-token",
    "DRY_RUN": "false",
    "VERCEL_ENV": "production",
}
DETAILS = {"full_name": "Example Employee", "email": "employee@example.com",
           "employee_code": "00199", "iqama_id": "2123456789"}
PROFILE = {"full_name": DETAILS["full_name"], "email": DETAILS["email"],
           "employee_code": DETAILS["employee_code"], "employee_uuid": "employee-uuid",
           "iqama_last4": "6789"}
HEADERS = {"Host": "attendance.example", "Origin": "https://attendance.example",
           "Content-Type": "application/json"}


class FakeRegistry:
    def __init__(self):
        self.sessions = set()
        self.people = {}
        self.connected_profiles = []

    def create_session(self, digest):
        self.sessions.add(digest)

    def has_session(self, digest):
        return digest in self.sessions

    def delete_session(self, digest):
        self.sessions.discard(digest)

    def connect(self, profile):
        self.connected_profiles.append(dict(profile))
        person_id = hashlib.sha256(profile["employee_code"].encode()).hexdigest()
        created = person_id not in self.people
        person = dict(profile, id=person_id, connected_at="2026-12-26T09:00:00+03:00")
        self.people[person_id] = person
        return dict(person), created

    def list_people(self):
        return list(self.people.values())

    def disconnect(self, person_id):
        return self.people.pop(person_id, None) is not None


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.registry = FakeRegistry()
        self.client = Mock()
        self.client.verify_connection.return_value = dict(PROFILE)
        self.env = dict(ENV)

    def request(self, resource="people", method="POST", body=None, *, headers=None, raw=None):
        if raw is None:
            raw = json.dumps(body if body is not None else DETAILS).encode()
        return handle_dashboard(resource, method, headers or HEADERS, raw,
                                env=self.env, registry=self.registry, client=self.client)

    def login(self):
        status, body, extra = self.request("session", body={"access_key": self.env["ADMIN_SECRET"]})
        self.assertEqual((status, body), (200, {"authenticated": True}))
        cookie = extra["Set-Cookie"].split(";", 1)[0]
        return dict(HEADERS, Cookie=cookie)

    def test_authentication_required_for_list_connect_and_disconnect(self):
        for method in ("GET", "POST", "DELETE"):
            with self.subTest(method=method):
                status, _, _ = self.request(method=method)
                self.assertEqual(status, 401)
        self.client.verify_connection.assert_not_called()
        self.assertEqual(self.registry.connected_profiles, [])

    def test_login_cookie_is_opaque_private_and_logout_revokes_session(self):
        status, body, extra = self.request("session", body={"access_key": ENV["ADMIN_SECRET"]})
        self.assertEqual(status, 200)
        cookie = extra["Set-Cookie"]
        for attribute in ("HttpOnly", "SameSite=Strict", "Secure", "Path=/api", "Max-Age=28800"):
            self.assertIn(attribute, cookie)
        token = cookie.split(";", 1)[0].split("=", 1)[1]
        self.assertNotIn(token, self.registry.sessions)
        self.assertNotIn(ENV["ADMIN_SECRET"], json.dumps(body) + cookie)
        headers = dict(HEADERS, Cookie=cookie.split(";", 1)[0])
        self.assertEqual(self.request("session", "GET", headers=headers)[0], 200)
        status, body, extra = self.request("session", "DELETE", headers=headers, raw=b"")
        self.assertEqual((status, body), (200, {"authenticated": False}))
        self.assertIn("Max-Age=0", extra["Set-Cookie"])
        self.assertEqual(self.request("session", "GET", headers=headers)[0], 401)

    def test_wrong_key_or_unknown_cookie_cannot_connect(self):
        self.env["UPSTASH_REDIS_REST_URL"] = ""
        self.assertEqual(self.request("session", body={"access_key": "wrong"})[0], 401)
        self.assertEqual(self.registry.sessions, set())
        self.env = dict(ENV)
        headers = dict(HEADERS, Cookie="jisr_session=" + "z" * 43)
        self.assertEqual(self.request(headers=headers)[0], 401)
        self.client.verify_connection.assert_not_called()

    def test_access_key_rotation_invalidates_existing_sessions(self):
        headers = self.login()
        self.env["ADMIN_SECRET"] = "rotated-admin-" + "r" * 40
        self.assertEqual(self.request("session", "GET", headers=headers)[0], 401)
        self.assertEqual(self.request(headers=headers)[0], 401)
        self.client.verify_connection.assert_not_called()

    def test_connect_only_succeeds_after_verified_profile_is_saved(self):
        headers = self.login()
        status, body, _ = self.request(headers=headers)
        self.assertEqual(status, 201)
        self.assertEqual(body["status"], "connected")
        self.client.verify_connection.assert_called_once_with(**DETAILS)
        self.assertEqual(self.registry.connected_profiles, [PROFILE])
        self.assertEqual(body["person"]["employee_code"], "00199")
        self.assertEqual(body["person"]["iqama_last4"], "6789")
        self.assertEqual(body["mode"], "live")
        for private in (DETAILS["iqama_id"], PROFILE["employee_uuid"]):
            self.assertNotIn(private, json.dumps(body))

    def test_duplicate_connection_and_another_person_are_handled_separately(self):
        headers = self.login()
        self.assertEqual(self.request(headers=headers)[0], 201)
        status, body, _ = self.request(headers=headers)
        self.assertEqual((status, body["status"]), (200, "already_connected"))
        self.assertEqual(len(self.registry.people), 1)
        self.client.verify_connection.return_value = dict(PROFILE, employee_code="00200", employee_uuid="other-uuid")
        status, body, _ = self.request(headers=headers, body=dict(DETAILS, employee_code="00200"))
        self.assertEqual((status, body["status"]), (201, "connected"))
        self.assertEqual(len(self.registry.people), 2)

    def test_identity_mismatch_never_persists_or_exposes_private_provider_error(self):
        headers = self.login()
        self.client.verify_connection.side_effect = IdentityMismatch("private " + DETAILS["iqama_id"])
        status, body, _ = self.request(headers=headers)
        self.assertEqual((status, body["status"]), (422, "identity_mismatch"))
        self.assertNotIn(DETAILS["iqama_id"], json.dumps(body))
        self.assertEqual(self.registry.connected_profiles, [])

    def test_missing_api_and_provider_or_storage_failure_never_report_connected(self):
        headers = self.login()
        self.env["JISR_API_KEY"] = ""
        self.assertEqual(self.request(headers=headers)[0], 503)
        self.client.verify_connection.assert_not_called()
        self.env = dict(ENV)
        self.client.verify_connection.side_effect = UpstreamError("private provider body")
        status, body, _ = self.request(headers=headers)
        self.assertEqual(status, 502)
        self.assertNotIn("private provider body", json.dumps(body))
        self.assertEqual(self.registry.connected_profiles, [])
        self.client.verify_connection.side_effect = None
        self.registry.connect = Mock(side_effect=UpstreamError("private storage token"))
        status, body, _ = self.request(headers=headers)
        self.assertEqual(status, 502)
        self.assertNotIn("private storage token", json.dumps(body))

    def test_list_redacts_provider_uuid_and_full_iqama_and_disconnect_removes_person(self):
        headers = self.login()
        _, connected, _ = self.request(headers=headers)
        person_id = connected["person"]["id"]
        self.registry.people[person_id]["document_number"] = DETAILS["iqama_id"]
        status, body, _ = self.request(method="GET", headers=headers, raw=b"")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["people"]), 1)
        self.assertNotIn(DETAILS["iqama_id"], json.dumps(body))
        self.assertNotIn("employee_uuid", body["people"][0])
        self.assertEqual(self.request(method="DELETE", headers=headers, body={"id": "bad"})[0], 400)
        self.assertEqual(self.request(method="DELETE", headers=headers, body={"id": person_id})[0], 200)
        self.assertEqual(self.registry.people, {})

    def test_cross_origin_and_non_json_writes_are_rejected(self):
        headers = self.login()
        for origin in ("https://evil.example", "http://attendance.example", "null", "", "https://attendance.example/path"):
            with self.subTest(origin=origin):
                self.assertEqual(self.request(headers=dict(headers, Origin=origin))[0], 403)
        self.assertEqual(self.request(headers=dict(headers, **{"Content-Type": "text/plain"}))[0], 415)
        self.client.verify_connection.assert_not_called()

    def test_invalid_fields_and_request_shapes_do_not_reach_provider(self):
        headers = self.login()
        bad = [{}, [], dict(DETAILS, email="invalid"), dict(DETAILS, iqama_id="123"),
               dict(DETAILS, iqama_id="٢١٢٣٤٥٦٧٨٩"), dict(DETAILS, employee_code=199),
               dict(DETAILS, full_name="x" * 161), dict(DETAILS, full_name="Name\nInjected")]
        for body in bad:
            with self.subTest(body=body):
                self.assertEqual(self.request(headers=headers, body=body)[0], 400)
        self.assertEqual(self.request(headers=headers, raw=b"{")[0], 400)
        self.assertEqual(self.request(headers=headers, raw=b"x" * (MAX_BODY + 1))[0], 413)
        self.client.verify_connection.assert_not_called()

    def test_connected_does_not_imply_live_punching_when_dry_run_or_source_not_ready(self):
        headers = self.login()
        self.env["DRY_RUN"] = "true"
        status, body, _ = self.request(headers=headers)
        self.assertEqual((status, body["mode"]), (201, "dry_run"))
        self.env["DRY_RUN"] = "false"
        self.env["JISR_SOFTWARE_SOURCE_CONFIRMED"] = "false"
        status, body, _ = self.request(headers=headers)
        self.assertEqual((status, body["mode"], body["ready"]), (200, "paused", False))

    def test_preview_never_reports_live_scheduling(self):
        headers = self.login()
        self.env["VERCEL_ENV"] = "preview"
        status, body, _ = self.request(headers=headers)
        self.assertEqual((status, body["mode"], body["ready"]), (201, "paused", False))
        self.assertIn("production", body["message"])


if __name__ == "__main__":
    unittest.main()

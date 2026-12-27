import io
import os
from pathlib import Path
import shutil
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from uuid import uuid4

from agent.errors import UpstreamError
from scripts.check_jisr import main


ENV = {
    "JISR_BASE_URL": "https://api.jisr.net.sa/api",
    "JISR_SLUG": "example-tenant",
    "JISR_API_KEY": "private-test-key",
    "JISR_API_SECRET": "private-test-secret",
}


def page(records, current=1, total=1):
    return {"success": True, "data": {
        "employees": records,
        "pagination": {"current_page": current, "total_pages": total,
                       "next_page": current + 1 if current < total else None},
    }}


class FakeTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def request(self, method, url, headers=None, body=None):
        self.calls.append((method, url, headers, body))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


class ConnectionCheckTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(__file__).resolve().parents[1]
        self.root = self.workspace / f".connection-test-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(self.cleanup_fixture)

    def cleanup_fixture(self):
        resolved = self.root.resolve()
        if not resolved.is_relative_to(self.workspace) or resolved == self.workspace:
            raise RuntimeError("Refusing to remove a fixture outside the project.")
        shutil.rmtree(resolved)

    def run_check(self, transport, env=None, env_text=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        env_file = self.root / ".env.local"
        if env_text is not None:
            env_file.write_text(env_text, encoding="utf-8")
        with patch.dict(os.environ, ENV if env is None else env, clear=True), \
                patch("agent.jisr.JsonTransport", return_value=transport), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--env-file", str(env_file)])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_real_adapter_authenticates_and_reads_all_pages_without_punches_or_pii_output(self):
        transport = FakeTransport(
            {"success": True, "data": "private-access-token"},
            page([{"is_active": True, "full_name_en": "Private Person",
                   "email": "private@example.com", "document_number": "2123456789"}], total=2),
            page([{"is_active": True}, {"is_active": False}], current=2, total=2),
        )
        code, stdout, stderr = self.run_check(transport)
        self.assertEqual(code, 0)
        self.assertIn("2 active employees", stdout)
        self.assertIn("attendance-write permission and processing are untested", stdout)
        self.assertEqual(stderr, "")
        self.assertEqual([call[0] for call in transport.calls], ["POST", "GET", "GET"])
        self.assertTrue(transport.calls[0][1].endswith("/openapi/v1/auth"))
        self.assertTrue(all("/openapi/v1/employees?" in call[1] for call in transport.calls[1:]))
        self.assertTrue(all(call[3] is None for call in transport.calls))
        for private in [*ENV.values(), "private-access-token", "Private Person",
                        "private@example.com", "2123456789"]:
            self.assertNotIn(private, stdout + stderr)

    def test_missing_slug_and_invalid_base_url_fail_before_network(self):
        for override in ({"JISR_SLUG": ""}, {"JISR_BASE_URL": "https://untrusted.invalid"}):
            with self.subTest(override=override):
                transport = FakeTransport()
                code, stdout, stderr = self.run_check(transport, env=ENV | override)
                self.assertEqual(code, 1)
                self.assertIn("FAIL:", stderr)
                self.assertEqual(stdout, "")
                self.assertEqual(transport.calls, [])

    def test_local_file_loads_credentials_and_shell_values_take_precedence(self):
        file_env = ENV | {"JISR_SLUG": "file-tenant"}
        transport = FakeTransport({"success": True, "data": "private-access-token"}, page([]))
        code, _, stderr = self.run_check(
            transport, env={"JISR_SLUG": "shell-tenant"},
            env_text="\n".join(f'{key}="{value}"' for key, value in file_env.items()),
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(transport.calls[0][2]["slug"], "shell-tenant")
        self.assertEqual(transport.calls[0][2]["api-key"], ENV["JISR_API_KEY"])
        self.assertEqual(transport.calls[0][2]["secret"], ENV["JISR_API_SECRET"])

    def test_malformed_file_does_not_echo_its_private_contents(self):
        transport = FakeTransport()
        code, stdout, stderr = self.run_check(transport, env_text='PRIVATE="private-file-content')
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("Cannot load the environment file", stderr)
        self.assertNotIn("private-file-content", stderr)
        self.assertEqual(transport.calls, [])

    def test_http_status_is_reported_without_raw_upstream_messages(self):
        for message, expected_status in [
            ("Upstream HTTP 401; inspect the provider before retrying.", "HTTP 401"),
            ("Upstream HTTP 403; inspect the provider before retrying.", "HTTP 403"),
            ("private-provider-response private-access-token", None),
        ]:
            with self.subTest(message=message):
                transport = FakeTransport(UpstreamError(message))
                code, stdout, stderr = self.run_check(transport)
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("employee-list permission", stderr)
                if expected_status:
                    self.assertIn(expected_status, stderr)
                self.assertNotIn("private-provider-response", stderr)
                self.assertNotIn("private-access-token", stderr)
                self.assertEqual(len(transport.calls), 1)

    def test_directory_rejection_cannot_report_successful_connection(self):
        transport = FakeTransport(
            {"success": True, "data": "private-access-token"},
            {"success": False, "error": "private-provider-response"},
        )
        code, stdout, stderr = self.run_check(transport)
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertNotIn("private-provider-response", stderr)
        self.assertEqual(len(transport.calls), 2)

    def test_empty_directory_is_success_with_explicit_scope_notice(self):
        transport = FakeTransport({"success": True, "data": "private-access-token"}, page([], total=0))
        code, stdout, stderr = self.run_check(transport)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("0 active employees", stdout)
        self.assertIn("verify the API key's employee scope", stdout)


if __name__ == "__main__":
    unittest.main()

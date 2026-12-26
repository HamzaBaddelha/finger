from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import shutil
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts.check_deployment import EXPECTED_CRONS, check_deployment, main


class DeploymentChecksTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Path(__file__).resolve().parents[1]
        self.root = self.workspace / f".deployment-test-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(self.cleanup_fixture)
        (self.root / "api").mkdir()
        (self.root / "public").mkdir()
        (self.root / "public" / "index.html").write_text("<!doctype html><title>Agent</title>", encoding="utf-8")
        self.config = {
            "framework": None,
            "outputDirectory": "public",
            "functions": {"api/*.py": {"maxDuration": 60}},
            "crons": [{"path": path, "schedule": schedule} for path, schedule in EXPECTED_CRONS.items()],
        }
        self.write_config()
        (self.root / ".python-version").write_text("3.12\n", encoding="utf-8")
        (self.root / "pyproject.toml").write_text(
            '[project]\nrequires-python = ">=3.12,<3.13"\n', encoding="utf-8"
        )
        for route in EXPECTED_CRONS:
            (self.root / (route.lstrip("/") + ".py")).write_text(
                "from http.server import BaseHTTPRequestHandler\n"
                "class handler(BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        pass\n",
                encoding="utf-8",
            )

    def cleanup_fixture(self) -> None:
        resolved = self.root.resolve()
        if not resolved.is_relative_to(self.workspace) or resolved == self.workspace:
            raise RuntimeError("Refusing to remove a fixture outside the project.")
        shutil.rmtree(resolved)

    def write_config(self) -> None:
        (self.root / "vercel.json").write_text(json.dumps(self.config), encoding="utf-8")

    def test_valid_project_passes_without_secrets_or_git(self) -> None:
        self.assertEqual(check_deployment(self.root), [])

    def test_schedule_including_friday_fails(self) -> None:
        self.config["crons"][0]["schedule"] = "30 6 * * *"
        self.write_config()
        self.assertTrue(any("Friday excluded" in failure for failure in check_deployment(self.root)))

    def test_duplicate_route_cannot_hide_missing_checkout(self) -> None:
        self.config["crons"][1] = self.config["crons"][0].copy()
        self.write_config()
        self.assertTrue(any("Cron routes/schedules" in failure for failure in check_deployment(self.root)))

    def test_invalid_json_reports_failure(self) -> None:
        (self.root / "vercel.json").write_text("{", encoding="utf-8")
        self.assertTrue(any("Cannot read vercel.json" in failure for failure in check_deployment(self.root)))

    def test_wrong_framework_and_duration_fail(self) -> None:
        self.config["framework"] = "fastapi"
        self.config["functions"]["api/*.py"]["maxDuration"] = 300
        self.write_config()
        failures = check_deployment(self.root)
        self.assertTrue(any("framework" in failure for failure in failures))
        self.assertTrue(any("maxDuration" in failure for failure in failures))

    def test_static_output_cannot_expose_project_root(self) -> None:
        self.config["outputDirectory"] = "."
        self.write_config()
        self.assertTrue(any("outputDirectory must be public" in failure for failure in check_deployment(self.root)))

    def test_static_output_must_have_an_entrypoint(self) -> None:
        (self.root / "public" / "index.html").unlink()
        self.assertTrue(any("public/index.html" in failure for failure in check_deployment(self.root)))

    def test_python_pin_mismatch_fails(self) -> None:
        (self.root / ".python-version").write_text("3.13", encoding="utf-8")
        (self.root / "pyproject.toml").write_text(
            '[project]\nrequires-python = ">=3.12"\n', encoding="utf-8"
        )
        failures = check_deployment(self.root)
        self.assertTrue(any(".python-version" in failure for failure in failures))
        self.assertTrue(any("requires-python" in failure for failure in failures))

    def test_non_handler_class_fails(self) -> None:
        (self.root / "api" / "check_in.py").write_text("class handler: pass\n", encoding="utf-8")
        self.assertTrue(any("BaseHTTPRequestHandler subclass" in failure for failure in check_deployment(self.root)))

    def test_handler_without_get_fails(self) -> None:
        (self.root / "api" / "check_in.py").write_text(
            "from http.server import BaseHTTPRequestHandler\n"
            "class handler(BaseHTTPRequestHandler): pass\n", encoding="utf-8"
        )
        self.assertTrue(any("do_GET" in failure for failure in check_deployment(self.root)))

    def test_import_error_is_reported(self) -> None:
        (self.root / "api" / "check_in.py").write_text("raise RuntimeError('broken import')\n", encoding="utf-8")
        self.assertTrue(any("Cannot import api" in failure for failure in check_deployment(self.root)))

    def test_missing_route_fails(self) -> None:
        (self.root / "api" / "check_out.py").unlink()
        self.assertTrue(any("Missing Vercel entrypoint" in failure for failure in check_deployment(self.root)))

    def test_tracked_private_environment_files_fail_but_templates_pass(self) -> None:
        (self.root / ".git").mkdir()
        tracked = SimpleNamespace(stdout=".env.example\0.env.local\0.vercel/.env.production.local\0README.md\0")
        with patch("scripts.check_deployment.subprocess.run", return_value=tracked):
            failures = check_deployment(self.root)
        self.assertEqual(len(failures), 2)
        self.assertTrue(all("Private environment file" in failure for failure in failures))

    def test_unreadable_git_index_is_reported(self) -> None:
        (self.root / ".git").mkdir()
        with patch("scripts.check_deployment.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 10)):
            self.assertTrue(any("tracked files" in failure for failure in check_deployment(self.root)))

    def test_live_mode_calls_settings_validation(self) -> None:
        config_module = ModuleType("agent.config")
        calls = []

        class Settings:
            @staticmethod
            def from_env():
                calls.append("from_env")
                return Settings()

            def validate_live(self):
                calls.append("validate_live")
                raise ValueError("Missing API settings")

        config_module.Settings = Settings
        with patch.dict("sys.modules", {"agent.config": config_module}):
            failures = check_deployment(self.root, live=True)
        self.assertEqual(calls, ["from_env", "validate_live"])
        self.assertTrue(any("Live settings are not ready" in failure for failure in failures))

    def test_cli_reports_local_scope_and_status(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--root", str(self.root)]), 0)
        self.assertIn("does not run a Vercel build", output.getvalue())
        (self.root / ".python-version").unlink()
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(main(["--root", str(self.root)]), 1)
        self.assertIn("FAIL:", errors.getvalue())


if __name__ == "__main__":
    unittest.main()

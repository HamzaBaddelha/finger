"""Offline setup tests for the required name and Jisr employee number."""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4

from agent.config import Settings
from scripts.env import load_local_env
from scripts.setup import main


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(__file__).resolve().parents[1]
        self.root = self.workspace / f".setup-test-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(self.cleanup_fixture)
        shutil.copyfile(self.workspace / ".env.example", self.root / ".env.example")

    def cleanup_fixture(self):
        resolved = self.root.resolve()
        if not resolved.is_relative_to(self.workspace) or resolved == self.workspace:
            raise RuntimeError("Refusing to remove a fixture outside the project.")
        shutil.rmtree(resolved)

    def test_setup_saves_both_values_once_and_preserves_leading_zeros(self):
        output = io.StringIO()
        name = 'محمد "أحمد"'
        with patch("builtins.input", side_effect=["  " + name + "  ", " 0042 "]) as prompt, redirect_stdout(output):
            main(root=self.root)
        self.assertEqual(prompt.call_count, 2)
        with patch.dict(os.environ, {}, clear=True):
            load_local_env(self.root / ".env.local")
            settings = Settings.from_env()
            settings.validate_identity()
        self.assertEqual(settings.full_name, name)
        self.assertEqual(settings.employee_code, "0042")
        self.assertTrue(settings.dry_run)
        self.assertFalse(settings.software_source_confirmed)
        self.assertGreaterEqual(len(settings.cron_secret), 32)
        self.assertNotIn(settings.cron_secret, output.getvalue())
        self.assertNotIn(name, output.getvalue())
        self.assertNotIn("0042", output.getvalue())

    def test_existing_file_is_never_overwritten(self):
        target = self.root / ".env.local"
        target.write_text("EXISTING_VALUE=keep-me\n", encoding="utf-8")
        with patch("builtins.input") as prompt, self.assertRaises(SystemExit):
            main(root=self.root)
        prompt.assert_not_called()
        self.assertEqual(target.read_text(encoding="utf-8"), "EXISTING_VALUE=keep-me\n")

    def test_blank_name_or_employee_number_creates_no_file(self):
        for answers in (["   "], ["Test Employee", "  "]):
            with self.subTest(answers=answers), patch("builtins.input", side_effect=answers), self.assertRaises(SystemExit):
                main(root=self.root)
            self.assertFalse((self.root / ".env.local").exists())


if __name__ == "__main__":
    unittest.main()

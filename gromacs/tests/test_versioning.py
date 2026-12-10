"""Version format and step declaration tests."""

from __future__ import annotations

import os
import re
import unittest
from contextlib import redirect_stdout
from io import StringIO

from mdkit.cli import main
from mdkit.exceptions import ConfigError
from mdkit.steps import load_builtin_steps, load_steps
from mdkit.versioning import today_version, validate_version

from tests.helpers import TempWorkspace


class VersioningTests(unittest.TestCase):
    def setUp(self):
        self.ws = TempWorkspace()

    def tearDown(self):
        self.ws.cleanup()

    def test_format_validation(self):
        self.assertEqual(validate_version("26.1210.1"), "26.1210.1")
        self.assertRegex(today_version(1), r"^\d{2}\.\d{4}\.1$")
        for value in ("1.0", "26.1301.1", "26.1210.0", "26.1210"):
            with self.assertRaises(ConfigError):
                validate_version(value)

    def test_all_concrete_builtin_steps_have_date_versions(self):
        for name, step in load_builtin_steps().items():
            validate_version(step.version, name)

    def test_external_step_keeps_legacy_version_compatibility(self):
        steps_dir = os.path.join(self.ws.root, "steps")
        os.makedirs(steps_dir)
        with open(os.path.join(steps_dir, "bad.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "from mdkit.steps.base import Step\n"
                "class BadStep(Step):\n"
                "    name = 'bad'\n"
            )
        steps = load_steps(steps_dir)
        self.assertIn("bad", steps)

    def test_new_step_scaffold_uses_date_version(self):
        steps_dir = os.path.join(self.ws.root, "scaffold")
        with redirect_stdout(StringIO()):
            code = main(["new-step", "date_step", "--dir", steps_dir])
        self.assertEqual(code, 0)
        text = open(
            os.path.join(steps_dir, "date_step.py"), encoding="utf-8"
        ).read()
        match = re.search(r'version = "([^"]+)"', text)
        self.assertIsNotNone(match)
        validate_version(match.group(1))


if __name__ == "__main__":
    unittest.main()

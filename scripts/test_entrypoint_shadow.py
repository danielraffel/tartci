import tempfile
import unittest
from pathlib import Path

import entrypoint_shadow


class EntrypointShadowHelperTests(unittest.TestCase):
    def test_fake_home_path_order_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shadow = home / "bin"
            installed = home / ".local" / "bin"
            shadow.mkdir(parents=True)
            installed.mkdir(parents=True)
            for directory in (shadow, installed):
                command = directory / "leased-build"
                command.write_text("#!/bin/sh\n")
                command.chmod(0o755)
            rows = entrypoint_shadow.shadows(home, f"{shadow}:{installed}")
            self.assertEqual(rows[0]["shadow"], str(shadow / "leased-build"))
            self.assertEqual(rows[0]["installed"], str(installed / "leased-build"))

    def test_installed_path_first_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            installed = home / ".local" / "bin"
            installed.mkdir(parents=True)
            command = installed / "leased-build"
            command.write_text("#!/bin/sh\n")
            command.chmod(0o755)
            self.assertEqual(entrypoint_shadow.shadows(home, str(installed)), [])

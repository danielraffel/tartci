#!/usr/bin/env python3
"""Verify that the Linux golden requires an executable shellcheck."""
from __future__ import annotations

import unittest
from pathlib import Path

from test_linux_fleet_lane import GuestScriptTests


class GoldenShellcheckTests(unittest.TestCase):
    def run_golden(self, remove_shellcheck: bool = False):
        test_case = GuestScriptTests("test_golden_checks_pass_on_a_complete_golden")
        mutate = None
        if remove_shellcheck:
            mutate = lambda _root, _home, bin_dir, _osr: (bin_dir / "shellcheck").unlink()
        result = test_case.golden(mutate)
        test_case.doCleanups()
        return result

    def test_missing_shellcheck_fails_closed(self) -> None:
        result = self.run_golden(remove_shellcheck=True)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("TARTCI_GOLDEN_CHECK FAIL shellcheck not installed", result.stdout)

    def test_stub_shellcheck_allows_a_complete_golden(self) -> None:
        result = self.run_golden()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("FAIL", result.stdout)

    def test_bake_recipe_installs_shellcheck(self) -> None:
        recipe = (Path(__file__).resolve().parent.parent / "providers/tart-linux/provision.sh").read_text()
        install = recipe.split("apt-get install -y \\\n  libasound2-dev", 1)[1].split("\n\n", 1)[0]
        self.assertIn("shellcheck", install.split())


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""A folder on the keep list survives every tier that would otherwise remove it."""

from __future__ import annotations

import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import keep_folders  # noqa: E402
import pulp_reapers  # noqa: E402
import test_disk_reclaim_budget as budget  # noqa: E402
import test_tmp_checkouts as checkouts  # noqa: E402
import test_worktree_outputs as outputs  # noqa: E402
import testing_support  # noqa: E402

setUpModule = budget.setUpModule
tearDownModule = budget.tearDownModule
NAMES = (".pass-*", "special-*")


class BuildDirectories(budget.PassCase):
    @testing_support.requires_tomllib
    def test_a_kept_folder_keeps_its_build_directories_at_any_depth(self) -> None:
        kept = [self.tree(".pass-1", "wt", "build"), self.tree("lanes", "special-a", "build")]
        gone = [self.tree("other", "build"), self.tree("not-special-a", "build")]
        profile = self.base / "profile.toml"
        profile.write_text(f"[reclaim]\nkeep_folders = {list(NAMES)}\n".replace("'", '"'))
        self.addCleanup(os.environ.__setitem__, "TARTCI_FLEET_PROFILE",
                        os.environ["TARTCI_FLEET_PROFILE"])
        os.environ["TARTCI_FLEET_PROFILE"] = str(profile)
        self.run_pass()
        self.assertEqual([path.exists() for path in kept + gone], [True, True, False, False])

        # The list cannot be read, so nothing is removed and the pass fails.
        last = self.tree("last", "build")
        profile.write_text("[reclaim\n")
        with self.assertRaises(ValueError):
            self.run_pass()
        self.assertTrue(last.exists())

    def test_a_profile_without_a_toml_reader_stops_the_reclaim_pass(self) -> None:
        build = self.tree("worktree", "build")
        profile = self.base / "profile.toml"
        profile.write_text('[reclaim]\nkeep_folders = ["worktree"]\n')
        with mock.patch.dict(os.environ, {"TARTCI_FLEET_PROFILE": str(profile)}), \
                mock.patch.object(keep_folders, "tomllib", None):
            with self.assertRaisesRegex(ValueError, "no tomllib"):
                self.run_pass()
        self.assertTrue(build.exists())


class Checkouts(checkouts.Fixture):
    def test_a_finished_checkout_on_the_list_stays(self) -> None:
        kept, gone = self.clone("special-a"), self.clone("other")
        report = self.scan(keep_names=NAMES)
        self.assertEqual((kept.exists(), gone.exists()), (True, False), report)
        self.assertEqual(report["kept"], {"keep_folders": 1})


class WorktreeOutputs(outputs.Fixture):
    def test_build_output_in_a_folder_on_the_list_stays(self) -> None:
        kept, gone = self.output("special-a"), self.output("other")
        with mock.patch.object(outputs.wo, "command_lines", return_value=""):
            report = self.scan(keep_folders=NAMES)
        self.assertEqual((kept.exists(), gone.exists()), (True, False), report)


class Settings(unittest.TestCase):
    def test_a_bad_list_is_refused_and_a_good_one_reaches_every_tier(self) -> None:
        table = {"keep_folders": list(NAMES), "tmp_checkouts": True,
                 "worktree_roots": ["/Volumes/Example/agent-worktrees"]}
        self.assertEqual(pulp_reapers.validate_table(table), [])
        for tier in (checkouts.tc.settings_from_table(table, "a test"),
                     outputs.wo.settings_from_table(table)):
            self.assertEqual(tier[0]["keep_folders"], NAMES)
        for bad in ("name", ["a/b"], ["*"], [""], [7]):
            with self.subTest(bad=bad):
                self.assertTrue(pulp_reapers.validate_table({"keep_folders": bad}))
                with self.assertRaises(ValueError):
                    keep_folders.of({"keep_folders": bad})


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Worktree roots get a .metadata_never_index marker, idempotently and safely."""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import never_index  # noqa: E402
import testing_support  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent


class NeverIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = pathlib.Path(os.path.realpath(tmp.name))

    def test_fix_marks_the_declared_roots_and_only_those(self) -> None:
        wt, extra, other = (self.base / n for n in ("wt", "extra", "other"))
        for d in (wt, extra, other):
            d.mkdir()
        table = {"worktrees_root": str(wt), "extra_worktree_roots": [str(extra)]}
        result = never_index.apply(table, fix=True)
        self.assertEqual(result["roots"], {str(wt): "created", str(extra): "created"})
        self.assertTrue((wt / ".metadata_never_index").is_file())
        self.assertTrue((extra / ".metadata_never_index").is_file())
        self.assertFalse((other / ".metadata_never_index").exists())

    def test_a_second_pass_is_idempotent_and_keeps_existing_content(self) -> None:
        wt = self.base / "wt"
        wt.mkdir()
        (wt / ".metadata_never_index").write_text("mine")
        result = never_index.apply({"worktrees_root": str(wt)}, fix=True)
        self.assertEqual(result["roots"], {str(wt): "present"})
        self.assertEqual((wt / ".metadata_never_index").read_text(), "mine")

    def test_dry_run_writes_nothing(self) -> None:
        wt = self.base / "wt"
        wt.mkdir()
        result = never_index.apply({"worktrees_root": str(wt)}, fix=False)
        self.assertEqual(result["mode"], "dry-run")
        self.assertFalse((wt / ".metadata_never_index").exists())

    def test_a_missing_root_is_not_created(self) -> None:
        wt = self.base / "absent"
        result = never_index.apply({"worktrees_root": str(wt)}, fix=True)
        self.assertTrue(result["roots"][str(wt)].startswith("skipped"))
        self.assertFalse(wt.exists())

    def test_a_linked_root_and_a_linked_marker_are_not_written_through(self) -> None:
        real = self.base / "real"
        real.mkdir()
        link = self.base / "link"
        link.symlink_to(real)
        self.assertTrue(never_index.mark(str(link)).startswith("skipped"))
        self.assertFalse((real / ".metadata_never_index").exists())
        victim = self.base / "victim"
        (real / ".metadata_never_index").symlink_to(victim)
        self.assertEqual(never_index.mark(str(real)), "present")
        self.assertFalse(victim.exists())

    def test_home_and_whole_volume_roots_are_refused(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.base)}):
            self.assertTrue(never_index.mark(str(self.base)).startswith("skipped"))
            (self.base / "Library").mkdir()
            self.assertTrue(never_index.mark(str(self.base / "Library")).startswith("skipped"))
        self.assertFalse((self.base / ".metadata_never_index").exists())
        self.assertFalse((self.base / "Library" / ".metadata_never_index").exists())

    def test_no_profile_is_a_no_op(self) -> None:
        self.assertEqual(never_index.run(fix=True, profile=self.base / "none.toml"),
                         {"enabled": False})

    def test_the_reclaim_pass_runs_it(self) -> None:
        body = (ROOT / "disk_reclaim.py").read_text(encoding="utf-8")
        self.assertIn("import never_index", body)
        self.assertIn('receipt["never_index"] = never_index.run(', body)


if __name__ == "__main__":
    unittest.main()

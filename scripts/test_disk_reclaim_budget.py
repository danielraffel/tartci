#!/usr/bin/env python3
"""Time budgets of the reclaim pass, and where the next pass starts.

The clock is fake: listing or measuring a directory moves it, nothing sleeps.
"""

from __future__ import annotations

import io
import json
import pathlib
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Callable
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import disk_reclaim as dr  # noqa: E402
import fleet_doctor  # noqa: E402
import reclaim_status  # noqa: E402
import test_disk_reclaim as fixtures  # noqa: E402

setUpModule = fixtures.setUpModule
tearDownModule = fixtures.tearDownModule


class PassCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = pathlib.Path(tmp.name).resolve()
        self.root = self.base / "code"
        self.state = self.base / "state"
        self.root.mkdir()
        self.addCleanup(setattr, dr, "PASS_DEADLINE", dr.PASS_DEADLINE)
        self.addCleanup(setattr, dr, "STEP_DEADLINE", dr.STEP_DEADLINE)
        self.addCleanup(dr.SCAN_TIMEOUTS.clear)
        self.spent = 0.0
        self.asked: list[pathlib.Path] = []
        self.err = ""

    def tree(self, *parts: str) -> pathlib.Path:
        return fixtures.make_build_tree(self.root.joinpath(*parts), age_days=400)

    def run_pass(self, cost: Callable[[pathlib.Path], float] = lambda path: 0.0, *,
                 roots: list[pathlib.Path] | None = None, fix: bool = True) -> dict:
        """One pass in which looking into `path` takes `cost(path)` seconds."""
        real_scandir, real_clock = dr.bounded_scandir, time.monotonic
        self.asked = []

        def slow(path, timeout=None):
            path = pathlib.Path(path)
            limit = dr.PASS_DEADLINE if dr.STEP_DEADLINE is None else dr.STEP_DEADLINE
            left = limit - dr.time.monotonic()
            if left <= 0:
                raise dr.BudgetReached(tried=False)
            self.asked.append(path)
            if cost(path) > left:
                self.spent += left
                raise dr.BudgetReached(tried=True)
            self.spent += cost(path)
            return real_scandir(path, timeout)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(dr, "bounded_scandir", slow), \
                mock.patch.object(dr.time, "monotonic", lambda: real_clock() + self.spent), \
                mock.patch.object(dr, "active_command_lines", return_value=[]), \
                redirect_stdout(out), redirect_stderr(err):
            code = dr.main(["--roots", ":".join(map(str, roots or [self.root])),
                            "--json", *(["--fix"] if fix else []), "--maxdepth", "5",
                            "--min-age-days", "7", "--pressure-free-gb", "0",
                            "--state-dir", str(self.state)])
        self.err = err.getvalue()
        self.assertEqual(code, 0, self.err)
        return json.loads(out.getvalue())

    def saved(self) -> dict:
        path = self.state / dr.CURSORS_FILE
        return json.loads(path.read_text()) if path.exists() else {}


class ListingBudgetTests(PassCase):
    def test_a_slow_listing_still_leads_to_removals_in_the_same_pass(self) -> None:
        trees = [self.tree(f"wt-{n:02}", "build") for n in range(20)]
        report = self.run_pass(lambda path: 45.0 if path.parent == self.root else 0.0)
        gone = [path for path in trees if not path.exists()]
        self.assertTrue(gone)
        self.assertEqual(report["unmeasured_candidates"], 0)
        self.assertTrue(report["listing_cut_off"])
        self.assertEqual(dr.SCAN_TIMEOUTS, [])

    def test_passes_together_reach_every_tree_and_a_full_round_is_noted(self) -> None:
        trees = [self.tree(f"wt-{n:02}", "build") for n in range(20)]
        for passes in range(1, 9):
            report = self.run_pass(lambda path: 45.0 if path.parent == self.root else 0.0)
            if report["scan_by_root"][str(self.root)]["full_round"]:
                break
        self.assertEqual([path for path in trees if path.exists()], [])
        self.assertIn(passes, (3, 4, 5))

    def test_a_long_stretch_without_build_directories_does_not_stop_the_scan(self) -> None:
        for n in range(20):
            (self.root / f"empty-{n:02}").mkdir()
        last = self.tree("wt", "build")
        for _ in range(5):
            self.run_pass(lambda path: 45.0 if path.parent == self.root else 0.0)
        self.assertFalse(last.exists())

    def test_a_huge_nested_directory_is_resumed_inside(self) -> None:
        trees = [self.tree("worktrees", f"wt-{n:02}", "build") for n in range(12)]
        inside = self.root / "worktrees"
        self.run_pass(lambda path: 45.0 if path.parent == inside else 0.0)
        self.assertRegex(self.saved()[str(self.root)]["after"], r"^worktrees/wt-\d\d")
        self.run_pass(lambda path: 45.0 if path.parent == inside else 0.0)
        listed = [path for path in self.asked if path.parent == inside]
        self.assertGreater(listed[0].name, "wt-03")
        self.assertEqual([path for path in trees if path.exists()], [])

    def test_a_directory_that_uses_up_every_turn_is_passed_over(self) -> None:
        (self.root / "a-stuck").mkdir()
        tree = self.tree("b", "build")
        cost = lambda path: 1e9 if path.name == "a-stuck" else 0.0  # noqa: E731
        self.run_pass(cost)
        self.assertTrue(tree.exists())
        self.assertIn("a-stuck", self.err)
        self.run_pass(cost)
        self.assertFalse(tree.exists())

    def test_each_root_has_its_part_of_the_listing(self) -> None:
        other = self.base / "other"
        tree = fixtures.make_build_tree(other / "wt" / "build", age_days=400)
        (self.root / "a-stuck").mkdir()
        self.run_pass(lambda path: 1e9 if path.name == "a-stuck" else 0.0,
                      roots=[self.root, other])
        self.assertFalse(tree.exists())

    def test_a_root_inside_a_root_is_listed_once_and_to_its_own_depth(self) -> None:
        inner = self.root / "a" / "b" / "c"
        deep = self.tree("a", "b", "c", "d", "e", "f", "build")
        shallow = self.tree("wt", "build")
        report = self.run_pass(roots=[self.root, inner], fix=False)
        self.assertEqual(sorted(item["path"] for item in report["deleted"]),
                         sorted(map(str, (deep, shallow))))


class PositionTests(PassCase):
    def names(self, listing: dr.Listing) -> list[str]:
        return [path.parent.name for path in listing.found]

    def test_the_two_parts_cover_everything_once(self) -> None:
        for name in "abcd":
            self.tree(name, "build")
        for after in (("b",), ("b", "build"), ("bb",), ("b", "gone"), ("z",)):
            with self.subTest(after=after):
                first = dr.list_root(self.root, 5, after=after)
                second = dr.list_root(self.root, 5, until=after)
                self.assertEqual(sorted(self.names(first) + self.names(second)), list("abcd"))

    def test_a_saved_directory_that_is_gone_does_not_matter(self) -> None:
        trees = [self.tree(f"wt-{n:02}", "build") for n in range(12)]
        self.run_pass(lambda path: 45.0 if path.parent == self.root else 0.0)
        after = pathlib.PurePath(self.saved()[str(self.root)]["after"])
        shutil.rmtree(self.root / after.parts[0])
        self.run_pass()
        self.assertEqual([path for path in trees if path.exists()], [])

    def test_a_dry_run_does_not_move_the_position(self) -> None:
        for n in range(12):
            self.tree(f"wt-{n:02}", "build")
        self.run_pass(lambda path: 45.0 if path.parent == self.root else 0.0, fix=False)
        self.assertEqual(self.saved(), {})

    def test_damaged_state_starts_at_the_top(self) -> None:
        tree = self.tree("wt", "build")
        self.state.mkdir()
        for text in ("{", "[]", json.dumps({str(self.root): {"after": 7, "full_round": "x",
                                                             "last_turn": 1e18}})):
            (self.state / dr.CURSORS_FILE).write_text(text)
            self.run_pass(fix=False)
        self.run_pass()
        self.assertFalse(tree.exists())


class ExamineBudgetTests(PassCase):
    def test_what_is_not_reached_is_deferred_and_comes_first_next_time(self) -> None:
        trees = [self.tree(f"wt-{n}", "build") for n in range(6)]
        cost = lambda path: 200.0 if path.name == "build" else 0.0  # noqa: E731
        report = self.run_pass(cost)
        left = [path for path in trees if path.exists()]
        self.assertTrue(0 < len(left) < 6, left)
        self.assertEqual(report["unmeasured_candidates"], 0)
        self.assertEqual(report["deferred_candidates"], len(left))
        self.assertIsNone(report["scan_by_root"][str(self.root)]["full_round"])
        self.run_pass(cost)
        self.assertFalse(left[0].exists())

    def test_one_tree_that_takes_all_the_time_does_not_stop_the_next_pass(self) -> None:
        self.tree("a", "build")
        tree = self.tree("b", "build")
        cost = lambda path: 1e9 if path.parent.name == "a" else 0.0  # noqa: E731
        report = self.run_pass(cost)
        self.assertEqual((report["unmeasured_candidates"], report["deferred_candidates"]), (1, 1))
        self.run_pass(cost)
        self.assertFalse(tree.exists())

    def test_the_root_that_got_no_turn_goes_first(self) -> None:
        other = self.base / "other"
        first = self.tree("a", "build")
        second = fixtures.make_build_tree(other / "a" / "build", age_days=400)
        cost = lambda path: 1e9 if path == first else 0.0  # noqa: E731
        self.run_pass(cost, roots=[self.root, other])
        self.assertTrue(second.exists())
        self.run_pass(cost, roots=[self.root, other])
        self.assertFalse(second.exists())


class HonestResultTests(PassCase):
    def status(self, **changes: object) -> dict:
        path = self.state / "last-run.json"
        value = json.loads(path.read_text())
        value.update(changes)
        path.write_text(json.dumps(value))
        return reclaim_status.status(self.state, log_path=self.state / "no.log",
                                     now=value["finished_ts"])

    def test_a_cut_off_pass_is_incomplete_and_an_alarm_only_after_a_day(self) -> None:
        for n in range(12):
            self.tree(f"wt-{n:02}", "build")
        self.run_pass(lambda path: 45.0 if path.parent == self.root else 0.0)
        value = self.status()
        self.assertEqual(value["result"], "incomplete")
        self.assertIn("INCOMPLETE", reclaim_status.describe(value))
        self.assertIn("continues after wt-", reclaim_status.describe(value))
        self.assertEqual(fleet_doctor.check_reclaim(value).state, fleet_doctor.OK)
        scan = value["scan_by_root"][str(self.root)]
        for hours, state in ((23, fleet_doctor.OK), (25, fleet_doctor.PROBLEM)):
            seen = value["finished_ts"] - hours * 3600
            for key in ("first_seen", "full_round"):
                old = {**scan, "first_seen": seen, "full_round": None, key: seen}
                with self.subTest(hours=hours, key=key):
                    self.assertEqual(fleet_doctor.check_reclaim(
                        self.status(scan_by_root={str(self.root): old})).state, state)

    def test_mostly_unmeasured_is_a_problem(self) -> None:
        for name in "abc":
            self.tree(name, "build")
        self.run_pass()
        self.assertEqual(self.status()["result"], "ok")
        with mock.patch.object(dr, "newest_mtime", return_value=None):
            for name in "abc":
                self.tree(name, "build")
            self.run_pass()
        value = self.status()
        self.assertEqual(value["result"], "incomplete")
        self.assertEqual(fleet_doctor.check_reclaim(value).state, fleet_doctor.PROBLEM)
        half = self.status(examined_candidates=6)
        self.assertEqual(fleet_doctor.check_reclaim(half).state, fleet_doctor.OK)


if __name__ == "__main__":
    unittest.main()

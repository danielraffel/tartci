#!/usr/bin/env python3
"""A build folder that holds a file no build can make again is never build output."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import disk_reclaim  # noqa: E402
import hand_made  # noqa: E402


class HandMade(unittest.TestCase):
    def setUp(self) -> None:
        self.checkout = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.checkout, True)
        self.git("init", "-q")
        self.tree = self.checkout / "build-gate"
        self.write("CMakeCache.txt", "cache\n")
        self.write("lib/a.o", "object\n")

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.checkout), *args], check=True)

    def write(self, name: str, text: str = "text\n", tree: str = "") -> pathlib.Path:
        path = (self.checkout / tree if tree else self.tree) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def found(self) -> str | None:
        return hand_made.found(self.tree, self.checkout)

    def test_a_real_build_tree_holds_none(self) -> None:
        self.write("CMakeFiles/README.md")
        self.write("_deps/lib-src/docs/guide.md")
        self.write("Plugin.vst3/Contents/Resources/notes.txt")
        self.assertIsNone(self.found())

    def test_a_document_at_the_top_or_deeper_is_found(self) -> None:
        for name in ("design.md", "notes/plan.txt", "release/letter.pdf", "doc/sketch.png",
                     "run-tests.sh", ".env", "UPPER.MD"):
            with self.subTest(name):
                path = self.write(name)
                self.assertEqual(self.found(), name)
                path.unlink()

    def test_a_document_the_build_made_does_not_count(self) -> None:
        self.write("docs/index.html")
        self.write("out/licence list.txt")
        self.write("tests/closure-report.txt")
        self.write("build.ninja", "build docs/index.html | out/licence$ list.txt: gen a\n"
                                  "build tests/all-tests: link b\n")
        self.assertIsNone(self.found())
        self.write("docs/ideas.md")
        self.assertEqual(self.found(), "docs/ideas.md", "a document beside build output counts")

    def test_a_copy_of_a_tracked_file_does_not_count_and_an_edited_one_does(self) -> None:
        self.write("README.md", "tracked\n", tree="source")
        self.git("add", "source/README.md")
        copy = self.write("stage/README.md", "tracked\n")
        self.assertIsNone(self.found())
        copy.write_text("edited here\n")
        self.assertEqual(self.found(), "stage/README.md")

    def test_a_listing_that_a_tracked_script_writes_does_not_count(self) -> None:
        self.write("Graph.cmake", 'file(WRITE "${D}/graph.tsv" x)\n'
                                  'file(GENERATE OUTPUT "all-built-$<CONFIG>.txt")\n', tree="cmake")
        self.git("add", "cmake/Graph.cmake")
        self.write("graph.tsv")
        self.write("all-built-Release.txt")
        self.assertIsNone(self.found())
        self.write("ideas.txt")
        self.assertEqual(self.found(), "ideas.txt")

    def test_a_folder_that_cannot_be_read_is_not_build_output(self) -> None:
        locked = self.write("locked/a.o").parent
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        self.assertEqual(self.found(), hand_made.UNREADABLE)
        self.assertEqual(hand_made.found(self.checkout / "gone"), hand_made.UNREADABLE)

    def test_a_walk_that_takes_too_long_is_not_build_output(self) -> None:
        times = iter(range(0, 10_000, 200))
        self.assertEqual(hand_made.found(self.tree, clock=lambda: next(times)),
                         hand_made.UNREADABLE)

    def test_without_git_a_document_counts(self) -> None:
        self.write("graph.tsv")

        def broken(*_args, **_kw):
            raise subprocess.TimeoutExpired(["git"], 1)

        self.assertEqual(hand_made.found(self.tree, self.checkout, broken), "graph.tsv")

    def test_only_the_top_of_node_modules_is_read(self) -> None:
        self.tree = self.checkout / "node_modules"
        self.write("left-pad/README.md")
        self.assertIsNone(self.found())
        self.write("notes.md")
        self.assertEqual(self.found(), "notes.md")

    def test_the_old_build_folder_pass_keeps_it(self) -> None:
        def judge() -> tuple[bool, str]:
            old = time.time() - 60 * 86400
            for path in (*self.tree.rglob("*"), self.tree):
                os.utime(path, (old, old))
            return disk_reclaim.classify(self.tree, now=time.time(), min_age_days=30,
                                         active="")[:2]

        self.assertTrue(judge()[0])
        self.write("design.md")
        self.assertEqual(judge(), (False, "hand_made_file (design.md)"))

    def test_git_gets_only_the_time_the_walk_left(self) -> None:
        self.write("graph.tsv")
        given = []

        def git(*args, timeout: float, **_kw):
            given.append(timeout)
            return subprocess.CompletedProcess(args, 0, "", "")

        hand_made.found(self.tree, self.checkout, git, limit_s=5)
        self.assertTrue(given)
        self.assertLessEqual(max(given), 5)


if __name__ == "__main__":
    unittest.main()

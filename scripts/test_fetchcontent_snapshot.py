#!/usr/bin/env python3
"""A VM's FetchContent sources: stable against git rewrites, not against edits."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import fetchcontent_snapshot as snap  # noqa: E402

GIT_ENV = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "protocol.file.allow=always", *args], cwd=cwd, env=GIT_ENV,
                          check=True, capture_output=True, text=True).stdout.strip()


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.live = self.base / "fetchcontent-src"
        self.live.mkdir()
        inner = self.repo("inner", {"base.h": "base\n"})
        outer = self.repo("outer", {"sdk.h": "v1\n", "src/sdk.cpp": "int x;\n"})
        git(outer, "submodule", "add", "-q", str(inner), "base")
        git(outer, "commit", "-qm", "submodule")
        self.first = git(outer, "rev-parse", "HEAD~1")
        self.dep = self.live / "sdk-1"
        git(self.base, "clone", "-q", "--recursive", str(outer), str(self.dep))
        (self.live / ".sdk-1.complete").write_text("ref=1\n")
        plain = self.live / "archive-2"
        plain.mkdir()
        (plain / "lib.a").write_text("lib")
        (plain / "link").symlink_to("lib.a")
        (self.live / ".archive-2.complete").write_text("ref=2\nsha256=aa\n")
        sleep = mock.patch.object(snap.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def repo(self, name: str, files: dict) -> Path:
        path = self.base / name
        path.mkdir()
        git(path, "init", "-q")
        for rel, text in files.items():
            (path / rel).parent.mkdir(exist_ok=True)
            (path / rel).write_text(text)
        git(path, "add", ".")
        git(path, "commit", "-qm", "one")
        return path

    def prepare(self) -> Path:
        return snap.prepare(self.live, 60)

    def rewrite_git_metadata(self) -> None:
        """What setup.sh does to an entry that is already at its pin."""
        for path in (self.dep / ".git/index", self.dep / ".git/modules/base/config"):
            fresh = path.with_name(path.name + ".new")
            fresh.write_bytes(path.read_bytes())
            os.replace(fresh, path)

    def during_copy(self, action, times: int = 1):  # type: ignore[no-untyped-def]
        """Run `action` just after each of the first `times` copies of the git entry."""
        real, left = snap.copy_entry, [times]

        def copy(source: Path, target: Path) -> None:
            real(source, target)
            if source.name == "sdk-1" and left[0] > 0:
                left[0] -= 1
                action()

        return mock.patch.object(snap, "copy_entry", copy)

    def test_the_copy_is_complete_and_git_accepts_it(self) -> None:
        path = self.prepare()
        self.assertNotEqual(path, self.live)
        self.assertEqual(sorted(p.name for p in path.iterdir()),
                         [".archive-2.complete", ".sdk-1.complete", "archive-2", "sdk-1"])
        self.assertEqual(os.readlink(path / "archive-2/link"), "lib.a")
        self.assertEqual(git(path / "sdk-1", "status", "--porcelain"), "")
        self.assertEqual(git(path / "sdk-1", "submodule", "status").split()[0],
                         git(self.dep / "base", "rev-parse", "HEAD"))

    def test_rewritten_git_metadata_is_not_a_change(self) -> None:
        with self.during_copy(self.rewrite_git_metadata):
            path = self.prepare()
        self.sleep.assert_not_called()
        self.rewrite_git_metadata()
        self.assertEqual(self.prepare(), path)

    def test_later_host_writes_do_not_reach_a_published_copy(self) -> None:
        path = self.prepare()
        before = (path / "sdk-1/.git/index").stat().st_ino
        self.rewrite_git_metadata()
        (self.dep / "sdk.h").write_text("changed\n")
        self.assertEqual((path / "sdk-1/.git/index").stat().st_ino, before)
        self.assertEqual((path / "sdk-1/sdk.h").read_text(), "v1\n")
        self.assertNotEqual(self.prepare(), path)

    def test_a_source_edited_in_the_middle_of_a_copy_is_copied_again(self) -> None:
        real, edited = snap.copy_entry, []

        def torn(source: Path, target: Path) -> None:
            if source.name == "sdk-1" and not edited:
                edited.append(True)
                (self.dep / "sdk.h").write_text("version two\n")
            real(source, target)

        with mock.patch.object(snap, "copy_entry", torn):
            path = self.prepare()
        self.assertEqual((path / "sdk-1/sdk.h").read_text(), "version two\n")
        self.assertEqual(self.sleep.call_count, 1)

    def test_sources_that_keep_changing_are_refused(self) -> None:
        real, count = snap.copy_entry, [0]

        def torn(source: Path, target: Path) -> None:
            if source.name == "sdk-1":
                count[0] += 1
                (self.dep / "sdk.h").write_text("x" * (10 + count[0]))
            real(source, target)

        with mock.patch.object(snap, "copy_entry", torn), \
                self.assertRaisesRegex(snap.NotStable, "sdk-1: its sources changed"):
            self.prepare()
        self.assertEqual(count[0], snap.ATTEMPTS)
        self.assertEqual([p.name for p in (self.base / snap.ROOT_NAME).iterdir()
                          if not p.name.startswith((".lock", ".metadata"))], [])

    def test_a_same_size_edit_and_a_moved_commit_are_changes(self) -> None:
        first = snap.entry_key(self.dep)
        (self.dep / "sdk.h").write_text("v2\n")
        second = snap.entry_key(self.dep)
        self.assertNotEqual(first, second)
        (self.dep / ".git/HEAD").write_text(self.first + "\n")
        third = snap.entry_key(self.dep)
        self.assertNotEqual(second, third)
        (self.dep / ".git/modules/base/HEAD").write_text("0" * 40 + "\n")
        self.assertNotEqual(third, snap.entry_key(self.dep))

    def test_locks_and_half_made_entries_are_left_out(self) -> None:
        lock = self.live / ".sdk-1.lock"
        lock.mkdir()
        (lock / "owner").write_text("pid=1\nhost=other\n")
        for name in ("a-1.partial", "a-1.incomplete.123", "a-1.stage.9", "a-1.old.9"):
            (self.live / name).mkdir()
        (self.dep / ".git/index.lock").write_text("")
        path = self.prepare()
        self.assertEqual(sorted(p.name for p in path.iterdir()),
                         [".archive-2.complete", ".sdk-1.complete", "archive-2", "sdk-1"])
        self.assertFalse((path / "sdk-1/.git/index.lock").exists())
        self.assertTrue((self.dep / ".git/index.lock").exists())

    def test_an_entry_still_being_cloned_is_left_out_and_added_later(self) -> None:
        index = (self.dep / ".git/index").read_bytes()
        (self.dep / ".git/index").unlink()
        path = self.prepare()
        self.assertFalse((path / "sdk-1").exists())
        self.assertTrue((path / "archive-2").is_dir())
        (self.dep / ".git/index").write_bytes(index)
        self.assertTrue((self.prepare() / "sdk-1/sdk.h").is_file())

    def test_an_archive_waits_for_its_marker(self) -> None:
        # setup.sh renames the archive into place, then writes the marker.
        marker = self.live / ".archive-2.complete"
        text = marker.read_text()
        marker.unlink()
        self.assertFalse((self.prepare() / "archive-2").exists())
        marker.write_text(text)
        path = self.prepare()
        self.assertTrue((path / "archive-2/lib.a").is_file())
        self.assertEqual((path / marker.name).read_text(), text)

    def test_a_new_digest_in_an_archive_marker_makes_a_new_copy(self) -> None:
        marker = self.live / ".archive-2.complete"
        marker.write_text("ref=2\ncompleted=1\n")
        first = self.prepare()
        marker.write_text("ref=2\ncompleted=2\n")
        self.assertEqual(self.prepare(), first)
        marker.write_text("ref=2\nsha256=bb\ncompleted=3\n")
        second = self.prepare()
        self.assertNotEqual(second, first)
        self.assertIn("sha256=bb", (second / marker.name).read_text())

    def test_a_git_entry_without_its_marker_is_still_copied(self) -> None:
        (self.live / ".sdk-1.complete").unlink()
        self.assertTrue((self.prepare() / "sdk-1/sdk.h").is_file())

    def test_a_killed_copy_is_removed_even_when_a_copy_is_reused(self) -> None:
        path = self.prepare()
        left = self.base / snap.ROOT_NAME / ".build-99"
        (left / "sdk-1").mkdir(parents=True)
        self.assertEqual(self.prepare(), path)
        self.assertFalse(left.exists())

    def test_two_boots_at_once_share_one_copy(self) -> None:
        self.sleep.side_effect = lambda _seconds: None
        found: list = []
        with mock.patch.object(snap, "copy_entry", wraps=snap.copy_entry) as copies:
            threads = [threading.Thread(target=lambda: found.append(self.prepare())) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0], found[1])
        self.assertEqual(copies.call_count, 2)  # one copy per entry, not per boot

    def test_old_copies_and_leftovers_go_but_recent_ones_stay(self) -> None:
        old = self.prepare()
        (self.dep / "sdk.h").write_text("two\n")
        recent = self.prepare()
        past = time.time() - snap.KEEP_UNUSED_SECONDS - 60
        os.utime(old, (past, past))
        (self.base / snap.ROOT_NAME / ".build-99").mkdir()
        (self.dep / "sdk.h").write_text("three\n")
        current = self.prepare()
        self.assertFalse(old.exists())
        self.assertTrue(recent.is_dir())
        self.assertTrue(current.is_dir())
        self.assertFalse((self.base / snap.ROOT_NAME / ".build-99").exists())

    def test_the_command_reports_a_refusal_as_try_again(self) -> None:
        with mock.patch.object(snap, "prepare", side_effect=snap.NotStable("x")):
            self.assertEqual(snap.main(["prepare", str(self.live)]), 75)
        self.assertEqual(snap.main(["prepare", str(self.base / "missing")]), 1)

    def test_a_linked_snapshot_directory_is_refused(self) -> None:
        (self.base / "elsewhere").mkdir()
        (self.base / snap.ROOT_NAME).symlink_to(self.base / "elsewhere")
        with self.assertRaisesRegex(OSError, "symbolic link"):
            self.prepare()


if __name__ == "__main__":
    unittest.main(verbosity=2)

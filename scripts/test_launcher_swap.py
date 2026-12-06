"""launcher_swap: the launcher path always names a whole bundle.

m5studio, 2026-12-06: a failed install's rollback ran `rm -rf` on the new
launcher, whose support tree is read-only. The removal stopped half way, the
restore trap aborted under errexit, and the host was left with
TartCILauncher.app/Contents/Resources and no Contents/MacOS.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import launcher_swap  # noqa: E402


def make_bundle(path: Path, tag: str, *, read_only_support: bool = True) -> Path:
    macos = path / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    exe = macos / "tartci-launcher"
    exe.write_text(f"#!/bin/sh\necho {tag}\n")
    exe.chmod(0o755)
    support = path / "Contents" / "Resources" / "support" / "scripts"
    support.mkdir(parents=True)
    (support / "tool.py").write_text(tag)
    (path / "Contents" / "Resources" / "bundle.json").write_text(json.dumps({"tag": tag}))
    if read_only_support:
        for root, dirs, files in os.walk(path / "Contents" / "Resources" / "support",
                                         topdown=False):
            for name in files:
                os.chmod(os.path.join(root, name), 0o444)
            os.chmod(root, 0o555)
    return path


def tag_of(path: Path) -> str:
    return json.loads((path / "Contents" / "Resources" / "bundle.json").read_text())["tag"]


def make_writable(path: Path) -> None:
    for root, dirs, _files in os.walk(path):
        for name in [root, *[os.path.join(root, d) for d in dirs]]:
            try:
                os.chmod(name, stat.S_IMODE(os.lstat(name).st_mode) | stat.S_IWUSR)
            except OSError:
                pass


class LauncherSwapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(lambda: (make_writable(self.root), self.temp.cleanup()))
        self.libexec = self.root / "libexec"
        self.libexec.mkdir()
        self.target = self.libexec / "TartCILauncher.app"
        self.backup_dir = self.root / "retired"
        self.backup_dir.mkdir()
        self.backup = self.backup_dir / "TartCILauncher.previous.app"
        self.aside = self.backup_dir / "TartCILauncher.failed.app"
        make_bundle(self.target, "old")
        self.candidate = make_bundle(self.libexec / ".TartCILauncher.app.cand", "new")

    def run_cli(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(HERE / "launcher_swap.py"), *args],
                              text=True, capture_output=True, check=False,
                              env={**os.environ, **env})

    def swap(self, **env: str) -> subprocess.CompletedProcess:
        return self.run_cli("swap", "--target", str(self.target), "--candidate",
                            str(self.candidate), "--backup", str(self.backup), **env)

    def restore(self, had_previous: str = "1") -> subprocess.CompletedProcess:
        return self.run_cli("restore", "--target", str(self.target), "--backup",
                            str(self.backup), "--aside", str(self.aside),
                            "--had-previous", had_previous)

    def test_swap_installs_the_new_bundle_and_keeps_the_previous(self) -> None:
        for env in ({}, {"TARTCI_LAUNCHER_SWAP_NO_EXCHANGE": "1"}):
            with self.subTest(env=env):
                if env:
                    make_writable(self.root)
                    self.temp.cleanup()
                    self.setUp()
                result = self.swap(**env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(tag_of(self.target), "new")
                self.assertEqual(tag_of(self.backup), "old")
                self.assertFalse(self.candidate.exists())

    def test_rollback_of_a_read_only_new_bundle_restores_a_valid_launcher(self) -> None:
        # The incident: the install failed after the swap (write-receipt),
        # and the new bundle's support tree is read-only.
        self.assertEqual(self.swap().returncode, 0)
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(launcher_swap.bundle_valid(self.target))
        self.assertEqual(tag_of(self.target), "old")
        self.assertTrue((self.target / "Contents/MacOS/tartci-launcher").is_file())
        self.assertFalse(self.aside.exists(), "the failed bundle is removed once aside")

    def test_a_fault_mid_replace_leaves_the_previous_launcher(self) -> None:
        cases = [({"TARTCI_LAUNCHER_SWAP_NO_EXCHANGE": "1"}, "install")]
        if sys.platform == "darwin":
            cases.append(({}, "after-exchange"))
        for env, step in cases:
            with self.subTest(step=step):
                make_writable(self.root)
                self.temp.cleanup()
                self.setUp()
                result = self.swap(TARTCI_TESTING="1", TARTCI_LAUNCHER_SWAP_FAULT=step, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(launcher_swap.bundle_valid(self.target))
                self.assertEqual(tag_of(self.target), "old")
                # The installer's rollback then finds no backup and leaves it.
                self.assertEqual(self.restore().returncode, 0)
                self.assertEqual(tag_of(self.target), "old")

    def test_a_fault_while_restoring_never_deletes_in_place(self) -> None:
        self.assertEqual(self.swap().returncode, 0)
        result = self.run_cli("restore", "--target", str(self.target), "--backup",
                              str(self.backup), "--aside", str(self.aside),
                              "--had-previous", "1", TARTCI_TESTING="1",
                              TARTCI_LAUNCHER_SWAP_FAULT="restore",
                              TARTCI_LAUNCHER_SWAP_NO_EXCHANGE="1")
        self.assertNotEqual(result.returncode, 0)
        # Nothing was removed: both bundles are whole, and an operator (or the
        # restore-snapshot command) can rename the previous one back.
        self.assertTrue(launcher_swap.bundle_valid(self.backup))
        # tartci#1566 HOLD 1566-r1-f5: the live path is never left empty by an
        # ordinary failure of the second rename; it holds a whole bundle.
        self.assertTrue(launcher_swap.bundle_valid(self.target))
        self.assertFalse(self.aside.exists())
        # And a retry without the fault finishes the restore.
        retry = self.run_cli("restore", "--target", str(self.target), "--backup",
                             str(self.backup), "--aside", str(self.aside),
                             "--had-previous", "1", TARTCI_TESTING="1",
                             TARTCI_LAUNCHER_SWAP_NO_EXCHANGE="1")
        self.assertEqual(retry.returncode, 0, retry.stdout)
        self.assertEqual(tag_of(self.target), "old")

    def restore_with_candidate(self, **env: str) -> subprocess.CompletedProcess:
        return self.run_cli("restore", "--target", str(self.target), "--backup",
                            str(self.backup), "--aside", str(self.aside),
                            "--had-previous", "1", "--candidate", str(self.candidate), **env)

    def test_a_swap_killed_after_its_exchange_is_exchanged_back(self) -> None:
        # Fable on tartci#1566: the candidate path then holds the PREVIOUS
        # bundle; the old rollback reported ok and cleanup deleted it.
        if sys.platform != "darwin":
            self.skipTest("renamex_np exchange is macOS-only")
        died = self.swap(TARTCI_TESTING="1", TARTCI_LAUNCHER_SWAP_DIE="after-exchange")
        self.assertEqual(died.returncode, 137)
        self.assertEqual(tag_of(self.target), "new")
        self.assertEqual(tag_of(self.candidate), "old")
        result = self.restore_with_candidate()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(tag_of(self.target), "old")
        self.assertFalse(self.candidate.exists())

    def test_a_swap_killed_between_renames_restores_and_drops_the_new_bundle(self) -> None:
        died = self.swap(TARTCI_TESTING="1", TARTCI_LAUNCHER_SWAP_DIE="after-backup",
                         TARTCI_LAUNCHER_SWAP_NO_EXCHANGE="1")
        self.assertEqual(died.returncode, 137)
        self.assertFalse(self.target.exists())
        result = self.restore_with_candidate()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(tag_of(self.target), "old")
        self.assertFalse(self.candidate.exists())

    def test_a_refused_swap_leaves_both_bundles(self) -> None:
        self.backup.mkdir()  # the swap refuses before touching anything
        self.assertNotEqual(self.swap().returncode, 0)
        self.backup.rmdir()
        result = self.restore_with_candidate()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(tag_of(self.target), "old")

    def test_restore_never_leaves_the_live_path_empty(self) -> None:
        # Fable on tartci#1566: rename-aside then rename-back had a moment
        # with no bundle; one exchange has none.
        if sys.platform != "darwin":
            self.skipTest("renamex_np exchange is macOS-only")
        self.assertEqual(self.swap().returncode, 0)
        died = self.run_cli("restore", "--target", str(self.target), "--backup",
                            str(self.backup), "--aside", str(self.aside),
                            "--had-previous", "1", TARTCI_TESTING="1",
                            TARTCI_LAUNCHER_SWAP_DIE="restore-mid")
        self.assertEqual(died.returncode, 137)
        self.assertTrue(launcher_swap.bundle_valid(self.target))
        self.assertEqual(tag_of(self.target), "old")

    def test_first_install_rollback_retires_the_new_bundle(self) -> None:
        make_writable(self.target)
        launcher_swap.remove_tree(self.target)
        self.assertEqual(self.swap().returncode, 0)
        self.assertEqual(self.restore(had_previous="0").returncode, 0)
        self.assertFalse(self.target.exists())

    def test_bundle_without_an_executable_is_invalid(self) -> None:
        broken = self.root / "broken.app"
        (broken / "Contents" / "Resources").mkdir(parents=True)
        self.assertFalse(launcher_swap.bundle_valid(broken))
        self.assertTrue(launcher_swap.bundle_valid(self.target))


if __name__ == "__main__":
    unittest.main()

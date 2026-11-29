#!/usr/bin/env python3
"""`tartci host mode auto|home|away`: a manual override every lane reads each poll.

`away` makes every lane overflow-only (jobs queued at least the overflow age,
default 1200 s) without a profile edit or reinstall; `home` is normal
participation; `auto`, and a missing or unreadable file, keep what the profile
rendered.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import testing_support  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "providers" / "tart-macos" / "host-mode.lib.sh"
RUNNER = ROOT / "providers" / "tart-macos" / "runner.sh"


class HostModeLibTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mode = self.tmp / "host-mode"
        self.events = self.tmp / "events"

    def apply(self, mode: str | None, rendered: int = 0, lane: int | None = None,
              overflow: int | None = None, polls: int = 1) -> tuple[str, str]:
        if mode is not None:
            self.mode.write_text(mode + "\n")
        env = {**os.environ, "TARTCI_HOST_MODE_FILE": str(self.mode)}
        for key in ("TARTCI_RUNNER_LANE_MIN_QUEUED_AGE_SECONDS",
                    "TARTCI_HOST_OVERFLOW_MIN_QUEUED_AGE_SECONDS"):
            env.pop(key, None)
        if lane is not None:
            env["TARTCI_RUNNER_LANE_MIN_QUEUED_AGE_SECONDS"] = str(lane)
        if overflow is not None:
            env["TARTCI_HOST_OVERFLOW_MIN_QUEUED_AGE_SECONDS"] = str(overflow)
        script = (f"set -uo pipefail\nMIN_QUEUED_AGE={rendered}\n"
                  f"event(){{ echo \"$1 $2\" >>{str(self.events)!r}; }}\n"
                  f"source {str(LIB)!r}\n"
                  + "tartci_host_mode_apply\n" * polls + "echo \"$MIN_QUEUED_AGE\"\n")
        out = subprocess.run(["/bin/bash", "-c", script], env=env, capture_output=True,
                             text=True, check=True).stdout.strip()
        events = self.events.read_text() if self.events.exists() else ""
        return out, events

    def test_no_mode_file_keeps_the_rendered_age_and_logs_nothing(self) -> None:
        self.assertEqual(self.apply(None, rendered=0), ("0", ""))
        self.assertEqual(self.apply(None, rendered=600)[0], "600")

    def test_away_makes_a_normal_lane_overflow_only(self) -> None:
        age, events = self.apply("away", rendered=0, polls=3)
        self.assertEqual(age, "1200")
        self.assertEqual(events.count("host_mode mode=away"), 1, "logged once, on the change")

    def test_away_keeps_a_longer_lane_age_and_honours_the_profile_age(self) -> None:
        self.assertEqual(self.apply("away", rendered=3600)[0], "3600")
        self.assertEqual(self.apply("away", rendered=0, overflow=600)[0], "600")

    def test_home_undoes_a_profile_overflow(self) -> None:
        # An `overflow = true` host rendered 1200; home is the lane's own age.
        self.assertEqual(self.apply("home", rendered=1200, lane=0)[0], "0")
        self.assertEqual(self.apply("auto", rendered=1200, lane=0)[0], "1200")

    def test_an_unreadable_mode_reads_auto(self) -> None:
        self.assertEqual(self.apply("sideways", rendered=0)[0], "0")


class HostModeCliTests(unittest.TestCase):
    def run_cli(self, home: Path, *args: str, battery: bool = False) -> subprocess.CompletedProcess:
        pmset = home / "pmset"
        pmset.write_text("#!/bin/sh\necho \"Now drawing from 'AC Power'\"\n"
                         + (" echo ' -InternalBattery-0 (id=1)\t100%; charged'\n" if battery else ""))
        pmset.chmod(0o755)
        env = {**os.environ, "HOME": str(home), "TARTCI_PMSET": str(pmset)}
        env.pop("TARTCI_HOST_MODE_FILE", None)
        return subprocess.run([str(ROOT / "tartci"), "host", "mode", *args], env=env,
                              capture_output=True, text=True, check=False, cwd=ROOT)

    @staticmethod
    def profile(home: Path, host_lines: str) -> None:
        path = home / ".config/tartci/macos-fleet-profile.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('schema = 1\n[host]\nid = "m5"\n' + host_lines)

    def test_away_is_refused_on_a_core_host(self) -> None:
        # A core host set away by mistake serves nothing younger than 20 min
        # while the capacity floor still counts it as serving.
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.assertEqual(self.run_cli(home, "away").returncode, 3, "no profile at all")
            self.profile(home, "")
            proc = self.run_cli(home, "away")
            self.assertEqual(proc.returncode, 3)
            self.assertIn("mobile = true", proc.stderr)
            self.assertFalse((home / ".tartci/state/host-mode").exists())
            self.assertEqual(self.run_cli(home, "home").returncode, 0, "home is always allowed")

    def test_away_is_allowed_on_a_laptop(self) -> None:
        # m5 is a MacBook: no profile key needed.
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.assertEqual(self.run_cli(home, "away", battery=True).returncode, 0)
            self.assertEqual((home / ".tartci/state/host-mode").read_text(), "away\n")

    @testing_support.requires_tomllib
    def test_show_without_a_mode_file_reads_auto_quietly(self) -> None:
        # The redirect from a missing file failed before stderr was silenced,
        # so `pool status` on a host that never set a mode printed an error.
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            proc = self.run_cli(home)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("host mode: auto", proc.stdout)
            self.assertEqual(proc.stderr, "")

    def test_set_and_show(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.profile(home, "mobile = true\n")
            self.assertIn("host mode: auto", self.run_cli(home).stdout)
            proc = self.run_cli(home, "away")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((home / ".tartci/state/host-mode").read_text(), "away\n")
            self.assertIn("host mode: away", self.run_cli(home).stdout)
            self.assertEqual(self.run_cli(home, "elsewhere").returncode, 2)
            self.assertEqual((home / ".tartci/state/host-mode").read_text(), "away\n")


class HostModeWiringTests(unittest.TestCase):
    def test_every_poll_applies_the_mode_before_the_admission_gate(self) -> None:
        source = RUNNER.read_text()
        apply = source.index("|| tartci_host_mode_apply\n    if ! tartci_pool_admission_open; then")
        self.assertGreater(apply, 0)
        self.assertIn('source "$TARTCI_ROOT/providers/tart-macos/host-mode.lib.sh"', source)
        # Sourced after MIN_QUEUED_AGE is parsed, so the rendered age is known.
        self.assertLess(source.index('MIN_QUEUED_AGE="${TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS:-0}"'),
                        source.index('source "$TARTCI_ROOT/providers/tart-macos/host-mode.lib.sh"'))


if __name__ == "__main__":
    unittest.main()

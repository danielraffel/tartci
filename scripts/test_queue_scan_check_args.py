#!/usr/bin/env python3
"""queue_scan.py --check-args: parse only, and refuse what a lane scan would.

2026-11-28: m3's vellum-gate lanes ran with forced discoveries 13, and every
queue scan refused its arguments (4046 > 4000 calls/hour). Self-update now
runs each lane's scan command with --check-args before it accepts a
generation, so the flag must refuse exactly what the scan refuses, and touch
nothing.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import queue_scan

SCRIPT = Path(__file__).resolve().parent / "queue_scan.py"


class CheckArgsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root),
                    "TARTCI_RUNNER_REPO": "Generous-Corp/vellum",
                    "TARTCI_RUNNER_LABELS": "self-hosted,macOS,ARM64,vellum-host-m3",
                    "TARTCI_RUNNER_WORKFLOW_TIERS": "vellum-build-macos|Locked macOS GPU proof\n"
                                                    "vellum-sterile-consumer|Locked macOS GPU proof",
                    "TARTCI_QUEUE_LANE_ID": "studio-vellum-gate",
                    "TARTCI_STATE_DIR": str(self.root / "state"),
                    # A scan would reach for this; --check-args must not.
                    "TARTCI_GH_CLI": str(self.root / "no-such-cli")}

    def check(self, env: dict[str, str], argv: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SCRIPT), "--check-args", *argv],
                              env=env, capture_output=True, text=True, timeout=60)

    def argvs(self, env: dict[str, str]) -> list[list[str]]:
        found = queue_scan.lane_scan_argvs(env)
        self.assertTrue(found)
        return found

    def test_forced_discoveries_13_is_refused_with_the_numbers(self) -> None:
        env = {**self.env, "TARTCI_QUEUE_FORCED_DISCOVERIES_PER_HOUR": "13"}
        for argv in self.argvs(env):
            result = self.check(env, argv)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("(4046 > 4000 calls/hour)", result.stderr)

    def test_control_forced_discoveries_8_parses_and_touches_nothing(self) -> None:
        env = {**self.env, "TARTCI_QUEUE_FORCED_DISCOVERIES_PER_HOUR": "8"}
        for argv in self.argvs(env):
            result = self.check(env, argv)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")
        # Apple's system Python may cache bytecode under ~/Library; nothing
        # the scanner owns (state, discovery cache, locks) is created.
        self.assertEqual(sorted(path.name for path in self.root.iterdir()
                                if path.name != "Library"), [])
        self.assertFalse((self.root / "Library" / "Logs").exists())

    def test_a_malformed_numeric_setting_is_a_refusal(self) -> None:
        env = {**self.env, "TARTCI_QUEUE_RUN_PAGES": "abc"}
        result = self.check(env, self.argvs(env)[0])
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("abc", result.stderr)

    def test_tiers_scan_per_class_and_a_yield_adds_the_priority_scan(self) -> None:
        env = {**self.env, "TARTCI_YIELD_TO_WORKFLOW_NAME": "Build and Test",
               "TARTCI_YIELD_TO_LABELS": "self-hosted,macOS,ARM64,pulp-build-vm",
               "TARTCI_YIELD_TO_REPO": "Generous-Corp/pulp"}
        argvs = self.argvs(env)
        self.assertEqual([argv[argv.index("--provider") + 1] for argv in argvs],
                         ["tart-macos-tier", "tart-macos-tier", "tart-macos-priority"])
        self.assertIn("self-hosted,macOS,ARM64,vellum-host-m3,vellum-build-macos", argvs[0])
        for argv in argvs:
            self.assertEqual(self.check(env, argv).returncode, 0)

    def test_a_lane_without_tiers_scans_its_workflow_names(self) -> None:
        env = {key: value for key, value in self.env.items()
               if key != "TARTCI_RUNNER_WORKFLOW_TIERS"}
        env["TARTCI_RUNNER_WORKFLOW_NAMES"] = "build\nprotected macOS build"
        (argv,) = self.argvs(env)
        self.assertEqual(argv[argv.index("--provider") + 1], "tart-macos")
        self.assertEqual([argv[i + 1] for i, arg in enumerate(argv) if arg == "--workflow"],
                         ["build", "protected macOS build"])
        self.assertEqual(self.check(env, argv).returncode, 0)


if __name__ == "__main__":
    unittest.main()

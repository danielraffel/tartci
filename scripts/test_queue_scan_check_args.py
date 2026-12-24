#!/usr/bin/env python3
"""queue_scan.py --check-args: parse only, and refuse what a lane scan would.

2026-11-28: m3's vellum-gate lanes ran with forced discoveries 13, and every
queue scan refused its arguments (4046 > 4000 calls/hour). Self-update now
runs each lane's scan command with --check-args before it accepts a
generation, so the flag must refuse exactly what the scan refuses, and touch
nothing.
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

sys.path.insert(0, str(Path(__file__).resolve().parent))

import queue_scan

SCRIPT = Path(__file__).resolve().parent / "queue_scan.py"
RUNNER = Path(__file__).resolve().parents[1] / "providers" / "tart-macos" / "runner.sh"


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


class RunnerParityTests(unittest.TestCase):
    """lane_scan_argvs is what runner.sh passes queue_scan.py, argument for argument.

    runner.sh runs with a `python3` on PATH that records each queue_scan.py
    argv (and answers 0) and hands every other call to the real interpreter.
    A change to either side that the other does not follow fails here.
    """

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        root = self.root = Path(self.td.name)
        self.record = root / "argv.jsonl"
        shim = root / "python3"
        shim.write_text(
            "#!/bin/bash\n"
            "case \"$1\" in */scripts/queue_scan.py)\n"
            f"  \"{sys.executable}\" -c 'import json,sys; open(sys.argv[1],\"a\")"
            ".write(json.dumps(sys.argv[2:])+\"\\n\")' "
            f"\"{self.record}\" \"${{@:2}}\"; echo 0; exit 0;;\n"
            "esac\n"
            f"exec \"{sys.executable}\" \"$@\"\n")
        for name in ("tart", "fake-gh"):
            (root / name).write_text("#!/bin/bash\nexit 0\n")
        for name in ("python3", "tart", "fake-gh"):
            path = root / name
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.env = {
            "HOME": str(root), "PATH": f"{root}:/bin:/usr/bin", "TART_HOME": str(root / "vms"),
            "TARTCI_STATE_DIR": str(root / "state"), "TARTCI_GH_CLI": "fake-gh",
            "TARTCI_EVENT_LOG": str(root / "state" / "events.jsonl"),
            "TARTCI_SHARED_QUEUE_CACHE": str(root / "queue-discovery.json"),
            "TARTCI_RUNNER_REPO": "Generous-Corp/vellum",
            "TARTCI_RUNNER_LABELS": "self-hosted,macOS,ARM64,vellum-host-m3",
            "TARTCI_QUEUE_LANE_ID": "studio-vellum-gate",
            "TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS": "30",
            "TARTCI_YIELD_TO_WORKFLOW_NAME": "Build and Test",
            "TARTCI_YIELD_TO_LABELS": "self-hosted,macOS,ARM64,pulp-build-vm",
            "TARTCI_YIELD_TO_REPO": "Generous-Corp/pulp",
        }

    def runner_argvs(self, env: dict[str, str], *modes: str) -> list[list[str]]:
        self.record.unlink(missing_ok=True)
        for mode in modes:
            result = subprocess.run(["bash", str(RUNNER), mode], env=env, capture_output=True,
                                    text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def assertParity(self, env: dict[str, str]) -> None:
        runner = self.runner_argvs(env, "--print-queue", "--print-priority-demand")
        self.assertGreaterEqual(len(runner), 2)
        self.assertEqual(queue_scan.lane_scan_argvs(env), runner)

    def test_tiers_match_runner_sh(self) -> None:
        self.assertParity({**self.env, "TARTCI_RUNNER_WORKFLOW_TIERS":
                           "vellum-build-macos|Locked macOS GPU proof\n"
                           "vellum-sterile-consumer|Locked macOS GPU proof"})

    def test_workflow_names_match_runner_sh(self) -> None:
        self.assertParity({**self.env,
                           "TARTCI_RUNNER_WORKFLOW_NAMES": "build\nprotected macOS build"})

    def test_one_workflow_name_matches_runner_sh(self) -> None:
        self.assertParity({**self.env, "TARTCI_RUNNER_WORKFLOW_NAME": "Build and Test"})

    def test_merge_group_priority_scan_matches_runner_sh(self) -> None:
        # A merge-group selection scans merge_group_labels under its own id.
        env = {**self.env, "TARTCI_RUNNER_WORKFLOW_NAME": "Build and Test",
               "TARTCI_YIELD_TO_LABELS": "self-hosted,macOS,ARM64,pulp-build-vm,pulp-build-pr-head",
               "TARTCI_YIELD_TO_LABELS_MERGE_GROUP": "self-hosted,macOS,ARM64,pulp-build-vm"}
        expected = queue_scan.lane_scan_argvs(env)
        self.assertEqual(len(expected), 3)
        self.record.unlink(missing_ok=True)
        selected = env["TARTCI_RUNNER_LABELS"] + ",vellum-build-macos-merge-group"
        result = subprocess.run(["bash", str(RUNNER), "--print-priority-demand",
                                 "--labels", selected],
                                env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        runner = [json.loads(line) for line in self.record.read_text().splitlines()]
        self.assertEqual(runner, expected[2:])
        self.assertIn("studio-vellum-gate-priority-merge-group", runner[0])
        # Control: a PR selection still scans the full set.
        self.assertEqual(self.runner_argvs(env, "--print-priority-demand"), expected[1:2])

    def test_release_priority_scan_matches_runner_sh(self) -> None:
        # A release selection scans release_labels under its own id, beside the
        # merge-group set.
        env = {**self.env, "TARTCI_RUNNER_WORKFLOW_NAME": "Build and Test",
               "TARTCI_YIELD_TO_LABELS": "self-hosted,macOS,ARM64,pulp-build-vm,pulp-build-pr-head",
               "TARTCI_YIELD_TO_LABELS_MERGE_GROUP": "self-hosted,macOS,ARM64,pulp-build-vm",
               "TARTCI_YIELD_TO_LABELS_RELEASE":
                   "self-hosted,macOS,ARM64,pulp-build-vm,pulp-build-merge-group"}
        expected = queue_scan.lane_scan_argvs(env)
        self.assertEqual(len(expected), 4)
        for label, want in (("vellum-build-macos-merge-group", expected[2:3]),
                            ("vellum-build-macos-release", expected[3:])):
            self.record.unlink(missing_ok=True)
            result = subprocess.run(
                ["bash", str(RUNNER), "--print-priority-demand", "--labels",
                 f"{env['TARTCI_RUNNER_LABELS']},{label}"],
                env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([json.loads(line) for line in self.record.read_text().splitlines()],
                             want)
        self.assertIn("studio-vellum-gate-priority-release", expected[3])

    def test_control_a_drifted_argument_is_caught(self) -> None:
        # The instrument can fail: one changed value is a mismatch.
        env = {**self.env, "TARTCI_RUNNER_WORKFLOW_NAME": "Build and Test"}
        runner = self.runner_argvs(env, "--print-queue")
        drifted = queue_scan.lane_scan_argvs({**env, "TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS": "31"})
        self.assertNotEqual(drifted[:1], runner)


if __name__ == "__main__":
    unittest.main()

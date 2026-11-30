#!/usr/bin/env python3
"""Tests for the host onboarding helpers (providers/common/onboard.lib.sh)."""

from __future__ import annotations

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "providers" / "common" / "onboard.lib.sh"


def _bash(script: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        text=True,
        capture_output=True,
        check=False,
        env={**os.environ, **(env or {})},
    )


class OnboardRoleTests(unittest.TestCase):
    def test_auto_derives_and_persists_role_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            role_file = Path(td) / "role"
            proc = _bash(
                textwrap.dedent(
                    f"""
                    set -euo pipefail
                    source {LIB}
                    tartci_onboard_role {ROOT}
                    cat "$TARTCI_ROLE_FILE"
                    """
                ),
                env={
                    "TARTCI_ROLE_FILE": str(role_file),
                    "TARTCI_HOST_CORES": "8",
                    "TARTCI_HOST_MEM_MB": "16384",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(role_file.read_text().strip(), "light")  # 8-core → light

    def test_existing_role_file_wins(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            role_file = Path(td) / "role"
            role_file.write_text("dedicated-builder\n")
            proc = _bash(
                f"set -euo pipefail; source {LIB}; tartci_onboard_role {ROOT}",
                env={"TARTCI_ROLE_FILE": str(role_file)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("dedicated-builder", proc.stdout)
            # operator intent preserved — not overwritten
            self.assertEqual(role_file.read_text().strip(), "dedicated-builder")


class OnboardVerifyTests(unittest.TestCase):
    def test_verify_passes_on_a_governed_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = _bash(
                f"set -euo pipefail; source {LIB}; tartci_onboard_verify {ROOT}",
                env={
                    "TARTCI_HOST_CORES": "8",
                    "TARTCI_HOST_MEM_MB": "16384",
                    "TARTCI_LEASE_DIR": td,
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("host onboarded", proc.stdout)


POOL_LIB = ROOT / "providers" / "common" / "pool.lib.sh"
TARTCI = ROOT / "tartci"


class OnboardJoinPausedTests(unittest.TestCase):
    def _run(self, td: str) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        state, part = Path(td) / "pool-state", Path(td) / "participation"
        env = {"TARTCI_POOL_STATE_FILE": str(state),
               "TARTCI_POOL_PARTICIPATION_FILE": str(part)}
        proc = _bash(f"set -euo pipefail; source {LIB}; tartci_onboard_join_paused", env)
        return proc, state, part

    def _admission_open(self, td: str) -> bool:
        env = {"TARTCI_POOL_STATE_FILE": str(Path(td) / "pool-state"),
               "TARTCI_POOL_PARTICIPATION_FILE": str(Path(td) / "participation")}
        return _bash(f"source {POOL_LIB}; tartci_pool_admission_open", env).returncode == 0

    def test_a_host_with_no_pool_state_joins_drained(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc, state, part = self._run(td)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(state.read_text().strip(), "draining")
            self.assertEqual(part.read_text().strip(), "0")
            self.assertFalse(self._admission_open(td))
            self.assertIn("tartci pool undrain", proc.stdout)

    def test_undrain_is_what_admits_it(self) -> None:
        # The documented step: the paused records are exactly what
        # `tartci pool undrain` accepts (state draining) and rewrites.
        with tempfile.TemporaryDirectory() as td:
            self._run(td)
            env = {"TARTCI_POOL_STATE_FILE": str(Path(td) / "pool-state"),
                   "TARTCI_POOL_PARTICIPATION_FILE": str(Path(td) / "participation")}
            read = _bash(f"source {POOL_LIB}; tartci_pool_read_state", env)
            self.assertEqual(read.stdout.strip(), "draining")

    def test_an_existing_host_is_left_exactly_as_found(self) -> None:
        cases = {
            "serving": {"pool-state": "on\n", "participation": "1\n"},
            "state only": {"pool-state": "on\n"},
            "participation only": {"participation": "1\n"},
            "legacy opted out": {"participation": "0\n"},
            "drained": {"pool-state": "draining\n", "participation": "0\n"},
        }
        for name, files in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as td:
                for fname, text in files.items():
                    (Path(td) / fname).write_text(text)
                proc, state, part = self._run(td)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("existing state kept", proc.stdout)
                for fname in ("pool-state", "participation"):
                    path = Path(td) / fname
                    if fname in files:
                        self.assertEqual(path.read_text(), files[fname])
                    else:
                        self.assertFalse(path.exists(), fname)

    def test_rerunning_setup_does_not_re_pause_an_undrained_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._run(td)
            (Path(td) / "pool-state").write_text("on\n")
            (Path(td) / "participation").write_text("1\n")
            self._run(td)
            self.assertTrue(self._admission_open(td))

    def test_setup_calls_it_after_the_verify_gate(self) -> None:
        body = TARTCI.read_text(encoding="utf-8")
        verify = body.index('tartci_onboard_verify "$HERE"')
        paused = body.index("tartci_onboard_join_paused")
        self.assertLess(verify, paused)
        self.assertIn("cmd_setup()", body[:paused])


if __name__ == "__main__":
    unittest.main(verbosity=2)

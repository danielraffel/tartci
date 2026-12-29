#!/usr/bin/env python3
"""Host quiet-window state and lease admission tests."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_quiet


ROOT = Path(__file__).resolve().parents[1]
LEASES = ROOT / "scripts" / "leases.py"
QUIET = ROOT / "scripts" / "host_quiet.py"


class HostQuietTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.quiet_path = self.home / "state" / "host-quiet.json"
        self.profile = self.home / "profile.toml"
        self.profile.write_text('schema = 1\n[host]\nid = "test"\n', encoding="utf-8")
        self.env = {**os.environ, "HOME": str(self.home),
                    "TARTCI_HOST_QUIET_FILE": str(self.quiet_path),
                    "TARTCI_FLEET_PROFILE": str(self.profile)}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_quiet(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(QUIET), *args], env=self.env,
                              capture_output=True, text=True, check=False)

    def acquire(self, lease_id: str, *extra: str) -> subprocess.CompletedProcess[str]:
        return self.acquire_as(lease_id, "agent-build", "build", "--class", "background", *extra)

    def acquire_as(self, lease_id: str, kind: str, priority: str, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(LEASES), "acquire", "--store-dir", str(self.home / "leases"),
             "--capacity", "8", "--reserved-gate-cores", "2", "--capacity-mem-mb", "0",
             "--id", lease_id, "--cores", "1", "--kind", kind,
             "--priority", priority, "--pid", str(os.getpid()), "--json", *extra],
            env=self.env, capture_output=True, text=True, check=False,
        )

    def test_background_is_refused_and_exempt_recorded(self) -> None:
        self.assertEqual(self.run_quiet("on", "--until", "1h", "--reason", "measurement").returncode, 0)
        refused = self.acquire("background")
        self.assertEqual(refused.returncode, 75)
        body = json.loads(refused.stdout)
        self.assertEqual(body["reason"], "quiet_window")
        exempt = self.acquire("exempt", "--quiet-exempt")
        self.assertEqual(exempt.returncode, 0, exempt.stderr)
        self.assertTrue(json.loads(exempt.stdout)["lease"]["quiet_exempt"])

    def test_a_build_that_names_no_class_is_refused_too(self) -> None:
        before = self.acquire_as("before", "ci-build", "build")
        self.assertEqual(before.returncode, 0, before.stdout)
        self.assertEqual(self.run_quiet("on", "--until", "1h", "--reason", "measurement").returncode, 0)
        for kind, priority in (("ci-build", "build"), ("ci-build", "99"), ("agent-build", "background")):
            with self.subTest(kind=kind, priority=priority):
                refused = self.acquire_as("unclassified", kind, priority)
                self.assertEqual(refused.returncode, 75, refused.stdout)
                self.assertEqual(json.loads(refused.stdout)["reason"], "quiet_window")
        exempt = self.acquire_as("exempt", "ci-build", "build", "--quiet-exempt")
        self.assertEqual(exempt.returncode, 0, exempt.stdout)

    def test_gate_and_vm_are_granted_during_quiet(self) -> None:
        self.assertEqual(self.run_quiet("on", "--until", "1h", "--reason", "measurement").returncode, 0)
        for kind, priority, *extra in (("gate-command", "gate"), ("linux-vm", "vm", "--disk-path", self.tmp.name)):
            with self.subTest(kind=kind):
                proc = self.acquire_as(kind, kind, priority, *extra)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_expiry_and_status_json(self) -> None:
        current = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        until = host_quiet.parse_until("10s", current=current)
        host_quiet.write(until, "run", self.quiet_path)
        active = host_quiet.read(self.quiet_path, current=current)
        self.assertEqual(active["reason"], "run")
        self.assertIsNone(host_quiet.read(self.quiet_path, current=until + dt.timedelta(seconds=1)))
        self.assertFalse(self.quiet_path.exists())
        proc = self.run_quiet("status", "--json")
        self.assertEqual(json.loads(proc.stdout), {"active": False})


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""A stopped holder of the lease lock must not hang the machine."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPTS = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
import leases  # noqa: E402

HOLD = """
import pathlib, sys, time
sys.path.insert(0, sys.argv[1])
import leases
with leases.locked_store(pathlib.Path(sys.argv[2])):
    print("held", flush=True)
    while not pathlib.Path(sys.argv[2], "let-go").exists():
        time.sleep(0.05)
"""


class StoppedHolder(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = pathlib.Path(temp.name)
        self.holder = subprocess.Popen(
            [sys.executable, "-c", HOLD, str(SCRIPTS), str(self.store)],
            stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.holder.stdout.close)
        self.addCleanup(self.holder.wait)
        self.addCleanup(self.holder.kill)
        self.assertEqual(self.holder.stdout.readline().strip(), "held")
        os.kill(self.holder.pid, signal.SIGSTOP)

    def leases(self, *args: str, limit: str = "1") -> tuple[int, dict, float]:
        env = dict(os.environ, TARTCI_LEASE_LOCK_SECS=limit)
        if not limit:
            del env["TARTCI_LEASE_LOCK_SECS"]
        # A VM lane reads an acquire with 2>&1, so its stderr must not add text.
        errors = subprocess.STDOUT if args[0] == "acquire" else subprocess.PIPE
        began = time.monotonic()
        # The timeout is the failure being tested: without a limit these hang.
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "leases.py"), *args,
             "--store-dir", str(self.store), "--json"],
            text=True, stdout=subprocess.PIPE, stderr=errors, check=False, env=env,
            timeout=60,
        )
        return proc.returncode, json.loads(proc.stdout), time.monotonic() - began

    def assert_refused(self, *args: str, limit: str = "1") -> float:
        rc, result, took = self.leases(*args, limit=limit)
        self.assertLess(took, 30, result)
        self.assertEqual((rc, result["reason"]), (75, "lease_lock_timeout"), result)
        self.assertIn(f"pid {self.holder.pid} ", result["message"])
        self.assertIn(f"kill -CONT {self.holder.pid}", result["message"])
        return took

    def test_every_command_returns_and_names_the_holder_then_works_again(self) -> None:
        self.assert_refused("status")
        self.assertGreaterEqual(self.assert_refused("status", limit=""), 10)
        self.assert_refused("release", "--id", "x")
        self.assert_refused("heartbeat", "--id", "x")
        self.assert_refused("acquire", "--id", "x", "--cores", "1")
        took = self.assert_refused("acquire", "--id", "x", "--cores", "1", "--wait-secs", "4")
        self.assertGreaterEqual(took, 4, "--wait-secs covers the lock wait")
        self.assertIsNone(self.holder.poll(), "the holder is left alone")

        os.kill(self.holder.pid, signal.SIGCONT)
        (self.store / "let-go").touch()
        self.assertEqual(self.holder.wait(timeout=30), 0)
        rc, result, _ = self.leases("status")
        self.assertNotIn("reason", result)
        self.assertIn("leases", result)
        self.assertFalse((self.store / "leases.lock.holder").exists())


class ShellHelper(unittest.TestCase):
    def run_helper(self, codes: str, commands: str) -> str:
        """Run `commands` with a leases.py that answers `codes` call by call."""
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "scripts").mkdir()
            calls = root / "calls"
            (root / "scripts" / "leases.py").write_text(
                "import pathlib, sys\n"
                f"log = pathlib.Path({str(calls)!r})\n"
                "made = len(log.read_text()) if log.exists() else 0\n"
                "log.write_text('.' * (made + 1))\n"
                f"sys.exit({codes}[made])\n"
            )
            script = (
                f'set -eu; . "{ROOT}/providers/common/vm-lease.lib.sh"; '
                f'TARTCI_ROOT="{root}"; {commands}'
            )
            subprocess.run(["bash", "-c", script], check=True, timeout=60)
            return calls.read_text()

    def test_a_busy_lock_does_not_end_the_heartbeat_and_a_lost_lease_does(self) -> None:
        calls = self.run_helper(
            "[75, 75, 1]",
            "TARTCI_VM_LEASE_HEARTBEAT_SECS=0.05; tartci_start_vm_lease_heartbeat x; "
            'wait "$TARTCI_ACTIVE_VM_LEASE_HEARTBEAT_PID"',
        )
        self.assertEqual(calls, "...")

    def test_a_release_is_retried_until_the_lock_is_free(self) -> None:
        calls = self.run_helper(
            "[75, 75, 0]",
            "TARTCI_VM_LEASE_RELEASE_RETRY_SECS=0.05; TARTCI_ACTIVE_VM_LEASE_ID=x; "
            "TARTCI_ACTIVE_VM_LEASE_HEARTBEAT_PID=; _tartci_vm_lease_bypass_state=(); "
            'tartci_release_vm_lease; [ -z "$TARTCI_ACTIVE_VM_LEASE_ID" ]',
        )
        self.assertEqual(calls, "...")


class GuardRunHandBack(unittest.TestCase):
    def test_a_busy_lock_after_the_writer_is_retried_not_abandoned(self) -> None:
        busy = leases.lease_lock.LockTimeout("busy")
        with mock.patch.object(
            leases, "finish_guard_run_once", side_effect=[busy, busy, None]
        ) as once, contextlib.redirect_stderr(io.StringIO()):
            leases.finish_guard_run(argparse.Namespace(id="x"), {}, None)
        self.assertEqual(once.call_count, 3)


if __name__ == "__main__":
    unittest.main()

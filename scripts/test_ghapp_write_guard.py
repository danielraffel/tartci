"""Every GitHub write from the alert modules goes through host_off._ghapp,
which refuses it under a test run."""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_off  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent
ALERTS = ("host_off", "peer_stall_alert", "tailnet_peer_alert", "vm_boot_alert")


class GhappWriteGuard(unittest.TestCase):
    def test_writes_are_refused_without_spawning_ghapp(self) -> None:
        writes = [
            ["api", "-X", "POST", "repos/o/r/issues/5/comments", "-f", "body=x"],
            ["api", "repos/o/r/issues/5", "-f", "state=closed"],
            ["api", "--method", "PATCH", "repos/o/r/issues/5"],
            ["issue", "comment", "5", "--body", "x"],
        ]
        with mock.patch.object(host_off.subprocess, "run",
                               side_effect=AssertionError("ghapp spawned")) as run:
            for args in writes:
                rc, text = host_off._ghapp(args, None)
                self.assertEqual(rc, 1, args)
                self.assertIn("refused", text)
            run.assert_not_called()

    def test_reads_still_reach_ghapp(self) -> None:
        done = mock.Mock(returncode=0, stdout="ok\n", stderr="")
        with mock.patch.object(host_off.subprocess, "run", return_value=done) as run:
            self.assertEqual(host_off._ghapp(["api", "repos/o/r/issues"], None), (0, "ok"))
            run.assert_called_once()

    def test_no_alert_module_shells_out_to_ghapp_itself(self) -> None:
        # Only host_off may spawn ghapp; the rest call host_off._ghapp. The one
        # allowed literal is tailnet_peer_alert's injectable runner for a read.
        allowed = {"tailnet_peer_alert": 1}
        for name in ALERTS:
            if name == "host_off":
                continue
            src = (SCRIPTS / f"{name}.py").read_text()
            found = len(re.findall(r"""\[["']ghapp["']""", src))
            self.assertEqual(found, allowed.get(name, 0), f"{name} names ghapp directly")


if __name__ == "__main__":
    unittest.main()

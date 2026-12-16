#!/usr/bin/env python3
"""A lane blocked over 30 min pages the lead once per lane per 30 min."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blocked_lane_alarm as alarm  # noqa: E402
import tartci_launchd_watchdog as watchdog  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def status(*lanes, measured=True):
    return {"host": "host-a", "fleet": {
        "managed": True,
        "serving": {"blocked": (bool(lanes) if measured else None),
                    "blocked_lanes": list(lanes)}}}


def lane(label, seconds, cause="disk"):
    return {"label": label, "blocked_seconds": seconds, "cause": cause,
            "reason": "disk_capacity_insufficient" if cause == "disk" else "",
            "volume_path": "/" if cause == "disk" else None}


class BlockedLaneAlarmTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.sent: list[str] = []
        env = mock.patch.dict(os.environ, {"TARTCI_LEAD_RELAY_COMMAND": "relay-cmd",
                                           "TARTCI_HOME": str(self.dir)})
        env.start()
        self.addCleanup(env.stop)
        self.current = status()

    def send(self, argv, text):
        self.sent.append(text)
        return 0, "ok"

    def runner(self, argv, timeout):
        return 0, json.dumps(self.current), ""

    def tick(self, minute):
        return alarm.alert_pass(now=minute * 60, runner=self.runner,
                                directory=self.dir / "receipts", send=self.send)

    def test_one_page_per_lane_per_thirty_minutes(self) -> None:
        self.current = status(lane("a", 1801), lane("b", 4000, cause="unserved"),
                              lane("c", 1799))
        out = self.tick(0)
        self.assertEqual(sorted(out["paged"]), ["a", "b"])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("lane a has been blocked 30 min (cause=disk", self.sent[0])
        for minute in (5, 10, 29):
            self.assertEqual(self.tick(minute)["paged"], [])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(sorted(self.tick(30)["paged"]), ["a", "b"])
        self.assertEqual(len(self.sent), 4)

    def test_a_lane_that_serves_again_is_cleared_once(self) -> None:
        self.current = status(lane("a", 2000))
        self.tick(0)
        self.current = status()
        out = self.tick(5)
        self.assertEqual(out["cleared"], ["a"])
        self.assertIn("no longer blocked", self.sent[-1])
        self.assertEqual(self.tick(10)["cleared"], [])
        self.assertEqual(len(self.sent), 2)

    def test_an_unreadable_status_is_an_error_not_quiet(self) -> None:
        out = alarm.alert_pass(now=0, runner=lambda argv, t: (1, "", "boom"),
                               directory=self.dir, send=self.send)
        self.assertIn("boom", out["error"])
        self.assertEqual(self.sent, [])

    def test_a_host_without_a_relay_says_so(self) -> None:
        self.current = status(lane("a", 2000))
        with mock.patch.dict(os.environ, {"TARTCI_LEAD_RELAY_COMMAND": ""}):
            out = self.tick(0)
        self.assertIn("no lead relay configured", out["failed"]["a"])
        self.assertEqual(self.sent, [])

    def test_unmeasured_serving_is_skipped(self) -> None:
        self.current = status(measured=False)
        self.assertIn("skipped", self.tick(0))

    def test_the_watchdog_prints_an_error_line(self) -> None:
        with mock.patch.object(alarm, "alert_pass",
                               return_value={"overdue": {"a": 14400}, "paged": [], "failed": {}}):
            line = watchdog.blocked_lane_pass()
        self.assertIn("launchd-watchdog: ERROR blocked lane: a blocked 240 min", line)
        with mock.patch.object(alarm, "alert_pass", return_value={"error": "pool status exited 1"}):
            self.assertIn("WARN blocked-lane check FAILED", watchdog.blocked_lane_pass())
        with mock.patch.object(alarm, "alert_pass", side_effect=RuntimeError("x")):
            self.assertIn("WARN blocked-lane check FAILED", watchdog.blocked_lane_pass())
        with mock.patch.object(alarm, "alert_pass",
                               return_value={"overdue": {}, "paged": [], "failed": {}}):
            self.assertIsNone(watchdog.blocked_lane_pass())


class StatusPrinterTests(unittest.TestCase):
    def render(self, fleet_json: str) -> str:
        script = (ROOT / "tartci").read_text()
        start = script.index('"$status_python" - "$fleet_readiness" <<\'PY\'\n')
        body = script[script.index("\n", start) + 1:]
        body = body[:body.index("\nPY\n")]
        done = subprocess.run([sys.executable, "-c", body, fleet_json], capture_output=True,
                              text=True, check=True, env={**os.environ, "TARTCI_STATUS_SCRIPTS": ""})
        return done.stdout

    def fleet(self, disk=None, lanes=None) -> str:
        return json.dumps({
            "managed": True, "fleet_ready": False, "verified_running_supervisors": 2,
            "expected_supervisors": 2, "problems": [],
            "serving": {"blocked": bool(lanes), "blocked_lanes": lanes or [],
                        "unmeasurable_lanes": []},
            "disk": disk or [],
        })

    def test_a_lane_blocked_over_thirty_minutes_prints_an_error(self) -> None:
        lanes = [
            {"label": "lane-a", "blocked_seconds": 14400, "streak": 3, "cause": "disk",
             "reason": "disk_capacity_insufficient"},
            {"label": "lane-b", "blocked_seconds": 1800, "streak": 1, "cause": "unserved"},
            {"label": "lane-c", "blocked_seconds": 5500, "streak": 9, "cause": "unserved"},
        ]
        out = self.render(self.fleet(lanes=lanes))
        self.assertIn("  ERROR: lane lane-a blocked 240 min (over 30 min; cause=disk)", out)
        self.assertIn("  ERROR: lane lane-c blocked 91 min (over 30 min; cause=unserved)", out)
        self.assertNotIn("ERROR: lane lane-b", out, "exactly 30 min is not over")
        self.assertIn(f"LANE_BLOCKED_ERROR_SECONDS = {alarm.ALARM_SECONDS}\n",
                      (ROOT / "tartci").read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)

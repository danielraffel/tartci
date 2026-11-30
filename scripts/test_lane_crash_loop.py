#!/usr/bin/env python3
"""lane_crash_loop: a lane whose launchd runs jump with no start-up event is flagged."""
from __future__ import annotations

import json
import plistlib
import tempfile
import unittest
from pathlib import Path

import lane_crash_loop as clc
import tartci_launchd_watchdog as wd

NOW = 1_800_000_000.0
LABEL = "com.danielraffel.tartci.tart-runner-macos-fleet.vellum-gate-pr.lane"


def printed(runs: int, exit_code: str = "1") -> str:
    return f"state = spawn scheduled\n\truns = {runs}\n\tlast exit code = {exit_code}\n"


class CrashLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.agents = self.root / "LaunchAgents"
        self.agents.mkdir()
        self.state = self.root / "state"
        self.log = self.root / "events.jsonl"
        (self.agents / f"{LABEL}.plist").write_bytes(plistlib.dumps(
            {"Label": LABEL, "EnvironmentVariables": {"TARTCI_EVENT_LOG": str(self.log)}}))
        self.runs = {LABEL: 100}
        self.opened: list[tuple[str, str]] = []

    def start_event(self, at: float, event: str = "job_assigned") -> None:
        with self.log.open("a") as handle:
            handle.write(json.dumps({"ts": clc._iso(at), "event": event}) + "\n")

    def run_pass(self, now: float) -> dict:
        def issue(title: str, body: str) -> tuple[int, str]:
            self.opened.append((title, body))
            return 0, "9"
        return clc.alert_pass(now, launch_agents_dir=str(self.agents), state_root=self.state,
                              reader=lambda label: printed(self.runs[label]),
                              issue=issue, close=lambda n: (0, ""), host="m3")

    def test_runs_jumping_50_in_10_minutes_with_no_startup_is_flagged(self) -> None:
        self.assertEqual([], self.run_pass(NOW)["found"])
        self.runs[LABEL] = 150
        out = self.run_pass(NOW + 600)
        self.assertEqual(1, len(out["found"]))
        found = out["found"][0]
        self.assertEqual((LABEL, 50, "1"), (found["lane"], found["runs_delta"],
                                            found["last_exit_code"]))
        self.assertEqual(1, len(self.opened))
        self.assertIn("lane crash loop", self.opened[0][0])
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual("lane_crash_loop", events[-1]["event"])
        self.assertEqual(50, events[-1]["fields"]["runs_delta"])
        # Once per episode, and it never stops the lane.
        self.runs[LABEL] = 190
        self.run_pass(NOW + 900)
        self.assertEqual(1, len(self.opened))

    def test_a_healthy_lane_is_not_flagged(self) -> None:
        self.run_pass(NOW)
        self.runs[LABEL] = 101
        self.assertEqual([], self.run_pass(NOW + 600)["found"])
        self.assertEqual([], self.opened)

    def test_a_loop_that_writes_supervisor_start_each_run_and_serves_no_job_is_flagged(self) -> None:
        # It starts up, then dies in the claim or the scan: the case a
        # "no start-up event" signature let through.
        self.run_pass(NOW)
        for k in range(50):
            self.start_event(NOW + 10 * k, "supervisor_start")
        self.runs[LABEL] = 150
        out = self.run_pass(NOW + 600)
        self.assertEqual([LABEL], [f["lane"] for f in out["found"]])

    def test_a_lane_that_served_a_job_in_the_window_is_not_flagged(self) -> None:
        self.run_pass(NOW)
        self.start_event(NOW + 300)
        self.runs[LABEL] = 150
        self.assertEqual([], self.run_pass(NOW + 600)["found"])

    def test_a_counter_reset_is_not_a_jump(self) -> None:
        self.run_pass(NOW)
        self.runs[LABEL] = 3
        self.assertEqual([], self.run_pass(NOW + 600)["found"])

    def test_the_issue_closes_when_the_loop_ends(self) -> None:
        self.run_pass(NOW)
        self.runs[LABEL] = 150
        self.run_pass(NOW + 600)
        self.start_event(NOW + 700)  # a job
        self.runs[LABEL] = 151
        self.assertEqual([], self.run_pass(NOW + 1200)["found"])

    def test_the_knob_turns_it_off(self) -> None:
        import os
        os.environ["TARTCI_LANE_CRASH_LOOP"] = "0"
        self.addCleanup(os.environ.pop, "TARTCI_LANE_CRASH_LOOP", None)
        self.run_pass(NOW)
        self.runs[LABEL] = 150
        self.assertEqual([], self.run_pass(NOW + 600)["found"])

    def test_the_watchdog_prints_a_warn_line(self) -> None:
        saved = clc.alert_pass
        self.addCleanup(setattr, clc, "alert_pass", saved)
        clc.alert_pass = lambda now, **kw: {"found": [{
            "lane": LABEL, "runs_delta": 50, "window_s": 600, "last_exit_code": "1"}]}
        line = wd.lane_crash_loop_pass(str(self.agents), now=NOW)
        self.assertIn("WARN lane crash loop", line)
        self.assertIn("50 launches in 10 min, last exit 1", line)


if __name__ == "__main__":
    unittest.main()

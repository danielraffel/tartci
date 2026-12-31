#!/usr/bin/env python3
"""A job near this host's own limit, or ended by it, is told to the lead once."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import job_limit_alarm as alarm  # noqa: E402
import tartci_launchd_watchdog as watchdog  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CAP_LIB = ROOT / "providers/tart-macos/macos-vm-cap.lib.sh"
NOW = float(int(time.time()))  # receipts are aged by their file times
LABEL = "com.danielraffel.tartci.host-a.vellum-gate"


def row(event: str, age: float, elapsed: int, **fields) -> str:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - age))
    return json.dumps({"ts": stamp, "event": event, "runner": "host-a-vellum-gate-1", "vm": "vm1",
                       "detail": f"elapsed={elapsed}s",
                       "fields": {"elapsed_s": elapsed, "limit_s": 7200, "repo": "o/r",
                                  "run_id": 11, "job_id": 22, **fields}})


class JobLimitAlarmTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.agents = self.dir / "agents"
        self.agents.mkdir()
        self.log = self.dir / "events.jsonl"
        (self.agents / f"{LABEL}.plist").write_bytes(plistlib.dumps(
            {"Label": LABEL, "EnvironmentVariables": {"TARTCI_EVENT_LOG": str(self.log)}}))
        env = mock.patch.dict(os.environ, {"TARTCI_LEAD_RELAY_COMMAND": "relay-cmd",
                                           "TARTCI_HOME": str(self.dir)})
        env.start()
        self.addCleanup(env.stop)
        self.sent: list[str] = []
        self.answer = (0, "ok")

    def send(self, argv, text):
        self.sent.append(text)
        return self.answer

    def tick(self, minute: float = 0):
        return alarm.alert_pass(str(self.agents), now=NOW + minute * 60, host="host-a",
                                send=self.send)

    def test_a_warning_names_the_job_the_limit_and_the_end_and_is_sent_once(self) -> None:
        self.log.write_text(row("job_assigned", 5460, 0) + "\n" + row("job_warn", 60, 5400) + "\n")
        self.assertEqual(len(self.tick()["told"]), 1)
        end = time.strftime("%H:%MZ", time.gmtime(NOW - 60 + 1800))
        self.assertEqual(self.sent, [
            f"[tartci] host-a: https://github.com/o/r/actions/runs/11/job/22 on lane {LABEL} "
            f"has run 90 min. Our own limit of 120 min stops it at {end}."])
        for minute in (1, 30, 58):
            self.assertEqual(self.tick(minute), {"told": [], "failed": []})
        self.assertEqual(len(self.sent), 1)

    def test_a_stopped_job_names_our_limit_as_the_cause(self) -> None:
        self.log.write_text(row("job_warn", 1860, 5400) + "\n" + row("job_timeout", 60, 7204) + "\n")
        self.assertEqual(len(self.tick()["told"]), 2)
        self.assertIn("our own limit of 120 min stopped https://github.com/o/r/actions/runs/11/job/22",
                      self.sent[1])
        self.assertIn("the network was not the cause", self.sent[1])

    def test_a_job_without_a_number_is_still_told(self) -> None:
        self.log.write_text(row("job_warn", 60, 5400, run_id=None, job_id=None) + "\n")
        self.tick()
        self.assertIn("a job of o/r (its number is not known)", self.sent[0])

    def test_a_failed_message_is_tried_again_and_never_silent(self) -> None:
        self.log.write_text(row("job_warn", 60, 5400) + "\n")
        self.answer = (1, "relay down")
        self.assertEqual(self.tick()["failed"][0][1], "relay down")
        self.answer = (0, "ok")
        self.assertEqual(self.tick(1)["told"], [])
        self.assertEqual(len(self.tick(6)["told"]), 1)
        self.assertEqual(self.tick(12)["told"], [])

    def test_a_host_without_a_relay_says_so(self) -> None:
        self.log.write_text(row("job_warn", 60, 5400) + "\n")
        with mock.patch.dict(os.environ, {"TARTCI_LEAD_RELAY_COMMAND": ""}):
            self.assertEqual(self.tick()["failed"][0][1], "no lead relay configured")

    def test_old_rows_and_rows_without_a_limit_send_nothing(self) -> None:
        old = json.loads(row("job_warn", 60, 5400))
        del old["fields"]
        self.log.write_text(row("job_warn", 3700, 5400) + "\n" + json.dumps(old) + "\n")
        self.assertEqual(self.tick(), {"told": [], "failed": []})

    def test_a_receipt_is_dropped_after_a_day(self) -> None:
        self.log.write_text(row("job_warn", 60, 5400) + "\n")
        self.tick()
        self.assertTrue(list(alarm.state_dir().glob("*.json")))
        self.tick(25 * 60)
        self.assertEqual(list(alarm.state_dir().iterdir()), [])

    def test_a_missing_log_sends_nothing(self) -> None:
        self.assertEqual(self.tick(), {"told": [], "failed": []})

    def test_the_watchdog_runs_the_check_and_reports_its_failure(self) -> None:
        self.log.write_text("")
        with mock.patch.object(alarm, "alert_pass",
                               return_value={"told": ["T."], "failed": [("F.", "down")]}):
            line = watchdog.job_limit_pass(str(self.agents))
        self.assertIn("WARN job limit: T. F. Lead message NOT sent (down).", line)
        with mock.patch.object(alarm, "alert_pass", side_effect=OSError("gone")):
            self.assertIn("job-limit check FAILED", watchdog.job_limit_pass(str(self.agents)))
        self.assertIn("job_limit_pass(args.launch_agents_dir)",
                      Path(watchdog.__file__).read_text(encoding="utf-8"))


class SlotRenewalTests(unittest.TestCase):
    """A job longer than a reservation's lifetime keeps its VM slot counted."""

    def count(self, age: int, renew: bool, owner: str = "$$") -> str:
        with tempfile.TemporaryDirectory() as tmp:
            done = subprocess.run(["/bin/bash", "-c", f"""
set -euo pipefail
export TARTCI_MACOS_RESV_DIR={tmp} TARTCI_MACOS_RESV_TTL=100
. {CAP_LIB}
printf '%s %s %s' "{owner}" "$(tartci_pid_token "{owner}")" "$(( $(date +%s) - {age} ))" >{tmp}/resv.a
{'tartci_renew_macos_slot ' + tmp + '/resv.a' if renew else ':'}
read -r _ _ ts <{tmp}/resv.a || true
printf '%s %s %s' "$(tartci_count_reservations)" "$(( $(date +%s) - ts < 40 ))" "$(ls -A {tmp} | wc -l | tr -d ' ')"
"""], capture_output=True, text=True, check=False)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout

    def test_only_an_ageing_reservation_of_its_own_supervisor_is_renewed(self) -> None:
        self.assertEqual(self.count(150, renew=False), "0 0 1")
        self.assertEqual(self.count(150, renew=True), "1 1 1")
        self.assertEqual(self.count(45, renew=True), "1 0 1")
        self.assertEqual(self.count(150, renew=True, owner="$PPID"), "0 0 1")

    def test_a_missing_reservation_is_not_recreated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["/bin/bash", "-c", f"""
set -euo pipefail
export TARTCI_MACOS_RESV_DIR={tmp}
. {CAP_LIB}
tartci_renew_macos_slot ""; tartci_renew_macos_slot {tmp}/resv.gone
"""], check=True)
            self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == "__main__":
    unittest.main()

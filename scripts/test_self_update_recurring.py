#!/usr/bin/env python3
"""Self-update starvation is named: deferred hours and the recurring refusal.

m5studio 2026-12-13 sat 156 h behind main. Its attempts alternated between a
heavy gate queue (a designed, bounded wait) and one real fault, `pool off`
refusing the drained Linux lane's `pool-off` heartbeat, seven times. No run of
identical refusals formed, so no status surface named the fault.
"""

from __future__ import annotations

import testing_support  # noqa: F401,E402
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import fleet_self_update as su

POOL_OFF = ("refused after drain: pool off refused (exit 12), nothing stopped: pool off "
            "refused: could not prove every owned lane idle (busy state unknown):\n"
            "  com.x.fleet-handbook-ci: unknown (unrecognised heartbeat phase 'pool-off')")
HEAVY = ("gate queue is heavy: 3 queued gate jobs this host serves (light is at most 1; "
         "oldest queued 25 min); draining now would idle this host's gate slots")
YIELD = "yielding the update turn to a host that has waited longer: studio (waiting since x)"


class RecurringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"TARTCI_HOME": str(self.home / ".tartci")})
        self.env.start()
        self.state = su.state_dir_for(self.home)
        (self.state / "attempts").mkdir(parents=True)
        self.n = 0

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def attempt(self, status: str, error: str = "", mode: str = "apply") -> None:
        self.n += 1
        path = self.state / "attempts" / f"20261213T{self.n:06d}Z-ce9ef329fd87.json"
        path.write_text(json.dumps({"mode": mode, "status": status, "error": error}))

    def skew(self, hours_behind: float) -> None:
        oldest = time.time() - hours_behind * 3600
        (self.state / "skew.json").write_text(json.dumps({
            "state": "behind", "behind": 19, "soak_seconds": 0,
            "oldest_undeployed": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(oldest))}))

    def test_a_fault_interleaved_with_designed_waits_is_named(self) -> None:
        for _ in range(4):
            self.attempt("refused", HEAVY)
            self.attempt("refused", POOL_OFF)
            self.attempt("refused", YIELD)
        found = su.recurring_refusal(self.state)
        self.assertEqual(found["count"], 4)
        self.assertIn("pool-off", found["last"])
        line = su.recurring_refusal_line(self.state)
        self.assertIn("RECURRING REFUSAL 4 of the last 4", line)
        self.assertIn(line, su.status_lines(self.state))
        self.assertIn("RECURRING REFUSAL", su.summary(self.home)["problem"])

    def test_designed_waits_alone_are_not_a_recurring_fault(self) -> None:
        for _ in range(6):
            self.attempt("refused", HEAVY)
            self.attempt("refused", YIELD)
        self.assertIsNone(su.recurring_refusal(self.state))

    def test_two_occurrences_are_below_the_threshold(self) -> None:
        self.attempt("refused", POOL_OFF)
        self.attempt("refused", HEAVY)
        self.attempt("refused", POOL_OFF)
        self.assertIsNone(su.recurring_refusal(self.state))

    def test_an_update_ends_the_window(self) -> None:
        for _ in range(3):
            self.attempt("refused", POOL_OFF)
        self.attempt("updated")
        self.attempt("refused", POOL_OFF)
        self.assertIsNone(su.recurring_refusal(self.state))

    def test_a_succeeded_apply_ends_the_window(self) -> None:
        for _ in range(3):
            self.attempt("refused", POOL_OFF)
        self.attempt("succeeded")
        self.attempt("refused", POOL_OFF)
        self.assertIsNone(su.recurring_refusal(self.state))

    def test_plans_do_not_count(self) -> None:
        for _ in range(3):
            self.attempt("refused", POOL_OFF, mode="plan")
        self.assertIsNone(su.recurring_refusal(self.state))

    def test_numbers_and_shas_do_not_split_one_cause(self) -> None:
        for minutes in (3, 17, 44):
            self.attempt("failed", f"lanes did not start after pool on in {minutes} s "
                                   f"for 4ab224b40348d78c (attempt {minutes})")
        self.assertEqual(su.recurring_refusal(self.state)["count"], 3)

    def test_deferred_hours_are_exposed_and_alarm_past_24h(self) -> None:
        self.skew(30)
        summary = su.summary(self.home)
        self.assertAlmostEqual(summary["self_update_deferred_hours"], 30.0, delta=0.2)
        self.assertIn("DEFERRED 30.0 h behind main, past the 24 h alarm", summary["problem"])
        self.assertTrue(any("past the 24 h alarm" in line
                            for line in su.status_lines(self.state)))

    def test_deferred_inside_24h_is_exposed_but_quiet(self) -> None:
        self.skew(5)
        summary = su.summary(self.home)
        self.assertAlmostEqual(summary["self_update_deferred_hours"], 5.0, delta=0.2)
        self.assertIsNone(su.deferred_alarm_line(self.state))

    def test_the_alarm_pages_the_lead_once_per_day(self) -> None:
        self.skew(30)
        for _ in range(3):
            self.attempt("refused", POOL_OFF)
        sent: list[str] = []
        import lead_relay
        real = lead_relay.page

        results: list[dict] = []

        def page(state, host, alarm_class, text, **kw):
            sent.append(alarm_class)
            results.append(real(state, host, alarm_class, text,
                                send=lambda argv, body: (0, ""), **kw))
            return results[-1]

        with mock.patch.dict(os.environ, {"TARTCI_LEAD_RELAY_COMMAND": "true"}), \
                mock.patch.object(lead_relay, "page", page):
            su.status_lines(self.state)
            su.status_lines(self.state)
        self.assertEqual(sent.count("self_update_deferred"), 2)
        self.assertNotEqual(results[0].get("skipped"), "daily limit")
        self.assertEqual(results[1].get("skipped"), "daily limit")
        relay = json.loads((self.state / "self-update-deferred-lead-relay.json").read_text())
        self.assertEqual(relay.get("key", "").split(":")[-1], "self_update_deferred")


if __name__ == "__main__":
    unittest.main()

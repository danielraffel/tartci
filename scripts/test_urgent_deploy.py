#!/usr/bin/env python3
"""Urgent deploys (fleet/urgent-deploys.json) against self-update's fake System.

2026-12-16: three merged fixes sat undeployed for 2 h or more because every
host's gate queue was heavy all day. A listed commit drains at the next pass;
everything that decides whether a target is safe still runs.
"""

from __future__ import annotations

import testing_support  # noqa: E402
testing_support.skip_module_without_tomllib()
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fleet_self_update as su
import tart_pin
import test_fleet_self_update as harness
import urgent_deploy as ud

ROOT = Path(__file__).resolve().parents[1]
NOW = harness.NOW
INSTALLED = harness.INSTALLED
T_OLD, T_NEW = harness.T_OLD, harness.T_NEW
DAY = 86400


def entry(commit: str | None = None, *, expires: float = NOW + DAY, **extra) -> dict:
    value = {"reason": "the fix for the backlog", "expires": su._iso(expires), **extra}
    if commit:
        value["commit"] = commit
    return value


class UrgentDeployTests(harness.Base):
    demand = harness.QueueLightTests.demand
    receipt = harness.QueueLightTests.receipt
    queue_step = harness.QueueLightTests.queue_step
    assertSteppedAsideForQueue = harness.QueueLightTests.assertSteppedAsideForQueue
    assertDrainedAnyway = harness.QueueLightTests.assertDrainedAnyway

    def setUp(self) -> None:
        super().setUp()
        self.demand(30)

    def manifest(self, *entries: dict) -> None:
        path = self.cfg.checkout / ud.MANIFEST
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema": ud.SCHEMA, "entries": list(entries)}))

    def events(self, name: str = "urgent_deploy") -> list:
        path = self.cfg.state_dir / "events.jsonl"
        if not path.exists():
            return []
        return [row for row in map(json.loads, path.read_text().splitlines())
                if row["event"] == name]

    def urgent_step(self) -> str:
        return next(s["detail"] for s in self.receipt()["steps"] if s["step"] == "urgent-deploy")

    # A listed commit drains; an unlisted one still steps aside.

    def test_a_listed_commit_drains_despite_a_30_job_queue(self) -> None:
        self.manifest(entry(T_OLD))
        self.assertDrainedAnyway(self.apply())
        self.assertIn(su.URGENT_DEPLOY_MARK, self.queue_step())
        self.assertIn("30 queued gate jobs", self.queue_step())
        self.assertEqual(T_OLD, self.sys.checked_out)
        [row] = self.events()
        self.assertEqual("m1", row["fields"]["host_id"])
        self.assertEqual([{"commit": T_OLD, "reason": "the fix for the backlog",
                           "expires": su._iso(NOW + DAY)}], row["fields"]["entries"])

    def test_without_the_manifest_the_same_update_steps_aside(self) -> None:
        # Control, same instrument: no entry.
        self.assertSteppedAsideForQueue(self.apply())
        self.assertEqual([], self.events())

    def test_an_unlisted_commit_still_steps_aside(self) -> None:
        self.manifest(entry("c" * 40))  # an installed commit: ignored quietly
        self.assertSteppedAsideForQueue(self.apply())
        self.assertNotIn(su.URGENT_DEPLOY_MARK, self.receipt()["error"])
        self.assertEqual([], self.events())

    def test_a_listed_pr_resolves_to_its_merge_commit(self) -> None:
        self.manifest({"pr": 1935, "reason": "disk floor", "expires": su._iso(NOW + DAY)})
        self.sys.log_lines = (f"{T_NEW} {int(NOW - 60)}\n"
                              f"{T_OLD} Merge pull request #1935 from someone/branch\n")
        urgent = su.urgency(self.cfg, self.sys, INSTALLED, T_OLD, NOW)
        self.assertEqual([T_OLD], [e["commit"] for e in urgent.matched])

    # Expired and malformed entries are ignored, with a note.

    def test_an_expired_entry_is_ignored(self) -> None:
        self.manifest(entry(T_OLD, expires=NOW - 60))
        self.assertSteppedAsideForQueue(self.apply())
        self.assertIn("expired", self.urgent_step())
        self.assertEqual([], self.events())

    def test_an_entry_expiring_too_far_ahead_is_ignored(self) -> None:
        self.manifest(entry(T_OLD, expires=NOW + 30 * DAY))
        self.assertSteppedAsideForQueue(self.apply())
        self.assertIn("more than 7 days away", self.urgent_step())

    def test_a_malformed_manifest_is_ordinary(self) -> None:
        path = self.cfg.checkout / ud.MANIFEST
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        self.assertSteppedAsideForQueue(self.apply())
        self.assertIn("unreadable", self.urgent_step())

    # Green checks, in-flight jobs and the turn are not skipped.

    def test_a_listed_commit_with_red_checks_is_still_refused(self) -> None:
        listed = "c" * 40
        self.sys.log_lines = (f"{T_NEW} {int(NOW - 60)}\n{listed} {int(NOW - 3600)}\n"
                              f"{T_OLD} {int(NOW - 7200)}\n")
        self.sys.checks[listed] = [{"name": "lint", "status": "completed",
                                    "conclusion": "failure"}]
        self.manifest(entry(listed))
        self.assertSteppedAsideForQueue(self.apply())
        self.assertNotEqual(listed, self.sys.checked_out)
        self.assertEqual([], self.events())

    def test_the_red_commit_once_green_drains(self) -> None:
        # Control, same instrument: the same listed commit with green checks.
        listed = "c" * 40
        self.sys.log_lines = (f"{T_NEW} {int(NOW - 60)}\n{listed} {int(NOW - 3600)}\n"
                              f"{T_OLD} {int(NOW - 7200)}\n")
        self.manifest(entry(listed))
        self.assertDrainedAnyway(self.apply())
        self.assertEqual(listed, self.sys.checked_out)

    def test_in_flight_jobs_are_still_awaited(self) -> None:
        self.manifest(entry(T_OLD))
        self.sys.offplan = [12, 12, 0]
        self.assertDrainedAnyway(self.apply())
        self.assertEqual(self.sys.clock - NOW, 2 * 45 + su.ANNOUNCE_SETTLE_SECONDS)

    def test_a_job_that_never_finishes_still_restores_the_host(self) -> None:
        self.manifest(entry(T_OLD))
        self.sys.offplan = [12]
        self.assertEqual(su.EXIT_FAILED, self.apply())
        self.assertEqual("on", self.sys.pool_state)
        self.assertIn("still mid-job", self.last()["error"])
        self.assertFalse(any("--apply" in " ".join(a) for a, _ in self.sys.calls))

    def test_only_one_host_updates_at_a_time(self) -> None:
        # A peer mid-update holds the turn. The urgent host waits for it with
        # a published place, so it takes the next turn.
        self.manifest(entry(T_OLD))
        self.sys.peer_markers["m5"] = {"host_id": "m5", "target": T_OLD, "ts": NOW - 60}
        self.assertDeferred(self.apply())
        self.assertEqual([], self.sys.mutations())
        self.assertFalse((self.cfg.state_dir / su.STEPPED_ASIDE_NAME).exists())
        # The peer finishes: the next pass takes the turn despite the queue.
        self.sys.peer_markers.clear()
        self.sys.calls.clear()
        self.assertDrainedAnyway(self.apply())
        self.assertIn(su.URGENT_DEPLOY_MARK, self.queue_step())

    def test_an_ordinary_update_steps_aside_while_a_peer_updates(self) -> None:
        # Control, same instrument: no entry, so no published place.
        self.sys.peer_markers["m5"] = {"host_id": "m5", "target": T_OLD, "ts": NOW - 60}
        self.assertEqual(su.EXIT_DEFERRED, self.apply())
        self.assertFalse((self.cfg.state_dir / "waiting.json").exists())
        self.assertEqual([], self.sys.mutations())

    # The per-window limit.

    def urgent_receipt(self, started: float, drained: bool = True) -> None:
        name = self.cfg.state_dir / "attempts" / "urgent.json"
        su._write_json(name, {
            "mode": "apply", "started_at": su._iso(started), "finished_at": su._iso(started + 600),
            "steps": [{"step": "queue-light", "detail": f"30 queued; {su.URGENT_DEPLOY_MARK}: x"},
                      *([{"step": "drain", "detail": "draining"}] if drained else [])]})
        os.utime(name, (0, 0))

    def test_one_urgent_drain_per_heavy_queue_window(self) -> None:
        self.urgent_receipt(NOW - 3600)
        self.manifest(entry(T_OLD))
        self.assertSteppedAsideForQueue(self.apply())
        self.assertIn("already drained for an urgent deploy", self.receipt()["error"])
        self.assertEqual([], self.events())

    def test_a_spent_window_does_not_publish_a_place_it_cannot_use(self) -> None:
        # The turn decision and the queue-light gate agree: a host whose
        # window is spent steps aside instead of holding a ticket.
        self.urgent_receipt(NOW - 3600)
        self.manifest(entry(T_OLD))
        self.sys.peer_markers["m5"] = {"host_id": "m5", "target": T_OLD, "ts": NOW - 60}
        self.assertEqual(su.EXIT_DEFERRED, self.apply())
        self.assertFalse((self.cfg.state_dir / "waiting.json").exists())

    def test_an_urgent_pass_refused_before_the_drain_does_not_spend_the_window(self) -> None:
        # A slow store volume refuses after the queue-light step: no drain,
        # so the next pass still drains for the entry.
        self.urgent_receipt(NOW - 3600, drained=False)
        self.manifest(entry(T_OLD))
        self.assertDrainedAnyway(self.apply())

    def test_a_refused_urgent_pass_logs_no_event(self) -> None:
        self.manifest(entry(T_OLD))
        self.sys.peer_markers["m5"] = {"host_id": "m5", "target": T_OLD, "ts": NOW - 60}
        self.assertDeferred(self.apply())
        self.assertEqual([], self.events())

    def test_an_entry_cannot_list_the_change_that_adds_it(self) -> None:
        self.manifest({"pr": 1935, "reason": "self", "expires": su._iso(NOW + DAY)})
        self.sys.log_lines = f"{T_OLD} Merge pull request #1935 from someone/branch\n"
        self.sys.diff_names[T_OLD] = ["scripts/runner.sh", str(ud.MANIFEST)]
        urgent = su.urgency(self.cfg, self.sys, INSTALLED, T_OLD, NOW)
        self.assertFalse(urgent.applies)
        self.assertIn("adds its own entry", "; ".join(urgent.notes))
        # Control, same instrument: the fix alone, listed by a later PR.
        self.sys.diff_names[T_OLD] = ["scripts/runner.sh"]
        self.assertTrue(su.urgency(self.cfg, self.sys, INSTALLED, T_OLD, NOW).applies)

    def test_an_urgent_drain_older_than_the_window_does_not_count(self) -> None:
        # Control, same instrument.
        self.urgent_receipt(NOW - su.QUEUE_HEAVY_MAX_DEFER_SECONDS - 60)
        self.manifest(entry(T_OLD))
        self.assertDrainedAnyway(self.apply())

    # Read-only plans, and Tart.

    def test_a_plan_reports_urgency_and_writes_no_event(self) -> None:
        self.manifest(entry(T_OLD))
        self.plan()
        self.assertIn(su.URGENT_DEPLOY_MARK, self.queue_step())
        self.assertEqual([], self.events())
        self.assertEqual([], self.sys.mutations())

    def tart(self, refusal: str | None) -> su.TartDecision:
        pin = tart_pin.Pin("2.44.0", "a" * 64, "0.26.0", "b" * 64)
        return su.TartDecision("2.43.0", pin, refusal)

    def test_a_tart_entry_matches_the_turn_that_upgrades_to_it(self) -> None:
        self.manifest({"tart": "2.44.0", "reason": "Tart fix", "expires": su._iso(NOW + DAY)})
        with mock.patch.object(su, "tart_decision", return_value=self.tart(None)):
            urgent = su.urgency(self.cfg, self.sys, INSTALLED, INSTALLED, NOW)
        self.assertTrue(urgent.applies)
        self.assertIn("Tart 2.44.0 (Tart fix)", urgent.names())

    def test_a_tart_entry_waits_for_the_tart_gates(self) -> None:
        # The canary and its soak still decide whether a Tart turn exists.
        self.manifest({"tart": "2.44.0", "reason": "Tart fix", "expires": su._iso(NOW + DAY)})
        for decision in (self.tart("waiting for canary m5"), None):
            with mock.patch.object(su, "tart_decision", return_value=decision):
                self.assertFalse(su.urgency(self.cfg, self.sys, INSTALLED, INSTALLED, NOW).applies)
        self.manifest({"tart": "2.45.0", "reason": "other", "expires": su._iso(NOW + DAY)})
        with mock.patch.object(su, "tart_decision", return_value=self.tart(None)):
            self.assertFalse(su.urgency(self.cfg, self.sys, INSTALLED, INSTALLED, NOW).applies)


class MatchTests(unittest.TestCase):
    MERGE = "e" * 40

    def entries(self, *values: dict) -> list:
        value = {"schema": ud.SCHEMA, "entries": list(values)}
        self.assertEqual([], ud.manifest_problems(value))
        return list(values)

    def test_an_unknown_commit_is_ignored_with_a_note(self) -> None:
        matched, notes = ud.match(self.entries(entry("d" * 40)), [(self.MERGE, "x")], NOW,
                                  deployed=lambda sha: False)
        self.assertEqual([], matched)
        self.assertIn("unknown commit", notes[0])

    def test_an_installed_commit_is_ignored_quietly(self) -> None:
        self.assertEqual(([], []), ud.match(self.entries(entry("d" * 40)), [], NOW,
                                            deployed=lambda sha: True))

    def test_pr_resolution_and_cross_check(self) -> None:
        commits = [(self.MERGE, "Merge pull request #1935 from a/b")]
        matched, _ = ud.match(self.entries(entry(pr=1935)), commits, NOW)
        self.assertEqual(self.MERGE, matched[0]["commit"])
        # A revert or a PR-internal commit that names #1935 is not its merge.
        revert = [(self.MERGE, 'Revert "Judge the VM disk floor on the Tart store (#1935)"')]
        self.assertEqual([], ud.match(self.entries(entry(pr=1935)), revert, NOW)[0])
        matched, notes = ud.match(self.entries(entry(self.MERGE, pr=1934)), commits, NOW)
        self.assertEqual([], matched)
        self.assertIn("merges #1935, not #1934", notes[0])
        matched, notes = ud.match(self.entries(entry(pr=1)), commits, NOW)
        self.assertEqual([], matched)
        self.assertIn("not in this update", notes[0])

    def test_malformed_entries(self) -> None:
        for bad in ({"commit": "abc", "reason": "r", "expires": "2026-12-18T00:00:00Z"},
                    {"commit": "e" * 40, "reason": "", "expires": "2026-12-18T00:00:00Z"},
                    {"commit": "e" * 40, "reason": "r"},
                    {"commit": "e" * 40, "reason": "r", "expires": "tomorrow"},
                    {"reason": "r", "expires": "2026-12-18T00:00:00Z"},
                    {"tart": "2.44", "reason": "r", "expires": "2026-12-18T00:00:00Z"},
                    {"tart": "2.44.0", "pr": 3, "reason": "r", "expires": "2026-12-18T00:00:00Z"},
                    {"pr": True, "reason": "r", "expires": "2026-12-18T00:00:00Z"},
                    {"commit": "e" * 40, "reason": "r", "expires": "2026-12-18T00:00:00Z",
                     "skip_checks": True}):
            self.assertTrue(ud.entry_problems(bad), bad)

    def test_the_checked_in_manifest_is_well_formed(self) -> None:
        value = json.loads((ROOT / ud.MANIFEST).read_text())
        self.assertEqual([], ud.manifest_problems(value))

    def test_the_safety_argument_is_written_down(self) -> None:
        self.assertIn("Urgency only moves the drain earlier", ud.__doc__)
        self.assertIn("target generation's checkout", ud.__doc__)
        runbook = (ROOT / "docs" / "runbook.md").read_text()
        self.assertIn("#### Rolling out an urgent fix", runbook)


if __name__ == "__main__":
    unittest.main()

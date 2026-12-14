#!/usr/bin/env python3
"""A host whose guest runners never reach GitHub stops booting VMs.

On m5 on a travel network (2026-11-28) every VM got an address and SSH, and
the JIT runner in the guest never printed "Connected to GitHub": each ended
at the 180 s listener startup cap (`listener_startup_timeout
never_listening=1`, rc=124), 58 VMs in 24 h and no job served. These tests
cover the breaker (scripts/runner_breaker.py), its shell side
(runner-breaker.lib.sh) and the listener that feeds it.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner_breaker as rb  # noqa: E402
from test_guest_heartbeat import Listener  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "providers" / "tart-macos" / "runner-breaker.lib.sh"
RUNNER = ROOT / "providers" / "tart-macos" / "runner.sh"
LINUX_RUNNER = ROOT / "providers" / "tart-linux" / "runner.sh"


class BreakerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.dict(os.environ, {"TARTCI_RUNNER_BREAKER_DIR": str(self.tmp / "b")})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("TARTCI_RUNNER_BREAKER", "TARTCI_RUNNER_BREAKER_K",
                     "TARTCI_RUNNER_BREAKER_SPAN_SECS", "TARTCI_RUNNER_BREAKER_COOLDOWN_SECS",
                     "TARTCI_RUNNER_BREAKER_COLLAPSE_SECS", "TARTCI_HOST_OVERFLOW"):
            os.environ.pop(name, None)
        os.environ["TARTCI_HOST_MODE_FILE"] = str(self.tmp / "host-mode")

    def fail_vm(self, at: float, lane: str = "lane-a", vm: str = "vm") -> dict:
        return rb.record("never_connected", lane, vm, None, now=at)

    def state(self) -> dict:
        return rb.read_state()


class TripTests(BreakerTestCase):
    def test_three_deprecated_linux_runner_outcomes_trip_and_report_incident(self) -> None:
        outcomes = [
            rb.record("runner_version_deprecated", "linux", f"vm{i}", None,
                      now=i, golden="fleet-handbook-linux-build", version="2.338.2")
            for i in range(3)
        ]
        self.assertEqual([result["tripped"] for result in outcomes], [False, False, True])
        self.assertEqual(self.state()["state"], "closed")
        name, detail = outcomes[-1]["events"][0]
        self.assertEqual(name, "runner_version_deprecated")
        self.assertIn("golden=fleet-handbook-linux-build", detail)
        self.assertIn("version=2.338.2", detail)
        self.assertEqual(rb.check("linux", now=4, golden="fleet-handbook-linux-build")["action"], "backoff")

    def test_deprecated_trip_stays_blocked_after_cooldown(self) -> None:
        for at in range(3):
            rb.record("runner_version_deprecated", "linux", f"vm{at}", None, now=at, golden="g")
        later = 3 + rb.cooldown_secs()
        self.assertEqual(rb.check("linux", now=later, golden="g")["action"], "backoff")
        rb.record("runner_version_deprecated", "linux", "in-flight", None, now=later + 1, golden="g")
        self.assertEqual(rb.check("linux", now=later + 2, golden="g")["action"], "backoff")
        self.assertIsNone(self.state().get("probe"))
        rb.record("connected", "sibling", "in-flight-healthy", None, now=later + 3)
        rb.operator("on", self_call=False)
        self.assertEqual(rb.check("linux", now=later + 4, golden="g")["action"], "backoff")
        rb.operator("undrain", self_call=False)
        self.assertEqual(rb.check("linux", now=later + 5, golden="g")["action"], "boot")

    def test_a_trip_blocks_only_its_own_golden(self) -> None:
        for at in range(3):
            rb.record("runner_version_deprecated", "lane-a", f"vm{at}", None, now=at,
                      golden="stale", version="2.336.0")
        self.assertEqual(rb.check("lane-a", now=9, golden="stale")["action"], "backoff")
        self.assertEqual(rb.check("lane-b", now=9, golden="healthy")["action"], "boot")
        self.assertEqual(self.state()["state"], "closed")

    def test_interleaved_completions_from_two_goldens_keep_separate_streaks(self) -> None:
        for at in range(3):
            rb.record("runner_version_deprecated", "a", f"s{at}", None, now=at * 3, golden="stale")
            rb.record("runner_not_deprecated", "b", f"h{at}", None, now=at * 3 + 1, golden="healthy")
        self.assertEqual(rb.check("a", now=20, golden="stale")["action"], "backoff")
        self.assertEqual(rb.check("b", now=20, golden="healthy")["action"], "boot")
        # and a healthy completion does not clear the stale golden's streak
        rb.operator("undrain", self_call=False)
        rb.record("runner_version_deprecated", "a", "s9", None, now=30, golden="stale")
        rb.record("runner_not_deprecated", "b", "h9", None, now=31, golden="healthy")
        rb.record("runner_not_deprecated", "a", "ok", None, now=32, golden="stale")
        self.assertEqual(self.state()["deprecated_streak"], [])

    def test_human_status_names_the_deprecated_version(self) -> None:
        for at in range(3):
            rb.record("runner_version_deprecated", "linux", f"vm{at}", None, now=at,
                      golden="old-golden", version="2.336.0")
        status = rb.human(rb.status())
        self.assertIn("runner_version_deprecated", status)
        self.assertIn("golden=old-golden version=2.336.0", status)

    def test_mixed_linux_runner_outcomes_clear_the_deprecated_streak(self) -> None:
        g = dict(golden="fleet-handbook-linux-build", version="2.338.2")
        rb.record("runner_version_deprecated", "linux", "vm1", None, now=0, **g)
        rb.record("runner_not_deprecated", "linux", "vm2", None, now=1, golden=g["golden"])
        rb.record("runner_version_deprecated", "linux", "vm3", None, now=2, **g)
        rb.record("runner_version_deprecated", "linux", "vm4", None, now=3, **g)
        self.assertEqual(self.state()["state"], "closed")
        self.assertEqual(len(self.state()["deprecated_streak"]), 2)
        self.assertEqual(rb.check("linux", now=4, golden=g["golden"])["action"], "boot")

    def test_three_never_connected_vms_spanning_ten_minutes_trip_it(self) -> None:
        self.assertFalse(self.fail_vm(0, vm="v1")["tripped"])
        self.assertFalse(self.fail_vm(360, lane="lane-b", vm="v2")["tripped"])
        result = self.fail_vm(720, vm="v3")
        self.assertTrue(result["tripped"])
        self.assertEqual(self.state()["state"], "open")
        (name, detail), = result["events"]
        self.assertEqual(name, "runner_unreachable")
        self.assertIn("vms=v1,v2,v3", detail)
        self.assertIn("signature=never_connected", detail)
        self.assertEqual(rb.check("lane-a", now=730)["action"], "backoff")

    def test_a_host_failing_every_two_minutes_still_trips_it(self) -> None:
        # The last three rows span only 4 minutes; the streak spans 10.
        results = [self.fail_vm(at, vm=f"v{at}")["tripped"] for at in range(0, 601, 120)]
        self.assertEqual(results, [False] * 5 + [True])
        self.assertEqual(self.state()["state"], "open")

    def test_the_streak_keeps_the_oldest_live_failure_at_the_collapse_floor(self) -> None:
        os.environ["TARTCI_RUNNER_BREAKER_SPAN_SECS"] = "3000"
        for i in range(30):
            self.assertFalse(self.fail_vm(i * 60, vm=f"v{i}")["tripped"])
        self.assertEqual(len(self.state()["streak"]), 30)

    def test_a_fast_cadence_past_the_row_cap_still_trips_on_the_span(self) -> None:
        os.environ["TARTCI_RUNNER_BREAKER_COLLAPSE_SECS"] = "0"
        results = [self.fail_vm(at, vm=f"v{at}")["tripped"] for at in range(0, 601, 5)]
        self.assertTrue(results[-1])
        self.assertFalse(any(results[:-1]))

    def test_three_lanes_failing_in_one_blip_do_not_trip_it(self) -> None:
        # One two-minute network blip that three lanes booted into is one event.
        for at, lane in ((0, "a"), (20, "b"), (45, "c")):
            self.assertFalse(self.fail_vm(at, lane=lane)["tripped"])
        self.assertEqual(self.state()["state"], "closed")
        self.assertEqual(rb.check("a", now=50)["action"], "boot")

    def test_a_blip_pair_and_one_more_failure_do_not_trip_it(self) -> None:
        # m5studio 2026-11-24 14:38Z/14:40Z: two lanes in one blip, then one
        # more ten minutes later. The pair is one event.
        for at, lane in ((0, "a"), (20, "b"), (620, "c")):
            self.assertFalse(self.fail_vm(at, lane=lane)["tripped"])
        self.assertEqual(len(self.state()["streak"]), 2)

    def test_rows_older_than_an_hour_age_out(self) -> None:
        self.fail_vm(0)
        self.fail_vm(400)
        self.assertFalse(self.fail_vm(4500)["tripped"], "the first two are over an hour old")
        state = self.state()
        self.assertEqual(len(state["streak"]), 1)
        state["streak"] = [{"vm": "old", "at": 1.0}]
        self.assertIsNone(rb.claims_withheld(state), "an hour-old row withholds nothing")

    def test_a_single_failure_never_trips_it_even_with_k_set_to_one(self) -> None:
        os.environ["TARTCI_RUNNER_BREAKER_K"] = "1"
        os.environ["TARTCI_RUNNER_BREAKER_SPAN_SECS"] = "0"
        self.assertFalse(self.fail_vm(0)["tripped"])
        self.assertEqual(rb.k_value(), 2)

    def test_a_connect_on_any_lane_clears_the_streak(self) -> None:
        self.fail_vm(0)
        self.fail_vm(400)
        rb.record("connected", "lane-z", "ok-vm", None, now=500)
        self.assertFalse(self.fail_vm(900)["tripped"])
        self.assertEqual(len(self.state()["streak"]), 1)

    def test_disabled_reads_and_writes_nothing(self) -> None:
        env = {**os.environ, "TARTCI_RUNNER_BREAKER": "0"}
        out = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/runner_breaker.py"),
                              "record", "--outcome", "never_connected", "--lane", "a"],
                             env=env, capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out)["events"], [])
        self.assertFalse((self.tmp / "b" / "breaker.json").exists())

    def test_a_corrupt_breaker_reads_closed(self) -> None:
        (self.tmp / "b").mkdir()
        (self.tmp / "b" / "breaker.json").write_text("{nope")
        self.assertEqual(rb.check("a", now=0)["action"], "boot")

    def test_keyed_check_propagates_a_locked_read_error(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        before = '{"state":"closed","streak":[],"deprecated_blocks":{"g":{}}}'
        path.write_text(before)
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("fixture unreadable")):
            with self.assertRaises(PermissionError):
                rb.check("a", golden="g")
        self.assertEqual(path.read_text(), before)

    def test_validate_status_blocked_and_locked_share_one_schema(self) -> None:
        directory = self.tmp / "b"
        directory.mkdir()
        path = directory / "breaker.json"
        self.assertEqual(rb.validate(), 0)  # missing reads as closed
        path.write_text(json.dumps({"state": "closed", "deprecated_blocks": {
            "g": {"version": "2.336.0", "at": "2026-12-09T00:00:00Z"}}}))
        self.assertEqual(rb.validate(), 0)
        for raw in ("{nope",
                    json.dumps({"state": "closed", "deprecated_blocks": []}),
                    json.dumps({"state": "bogus"}),
                    json.dumps({"state": "closed", "streak": {}}),
                    json.dumps([])):
            with self.subTest(raw=raw):
                path.write_text(raw)
                self.assertEqual(rb.validate(), 2)
                self.assertEqual(rb.main(["status"]), 2)
                self.assertEqual(rb.main(["status", "--json"]), 2)
                self.assertEqual(rb.blocked("g"), 2)
                self.assertEqual(path.read_text(), raw)  # read-only
        # Every reader holds the same malformed file.
        path.write_text(json.dumps({"state": "closed", "deprecated_blocks": []}))
        self.assertEqual(rb.blocked("g"), 2)
        self.assertEqual(rb.validate(), 2)
        self.assertEqual(rb.main(["validate"]), 2)

    def test_a_non_object_probe_holds_every_reader_and_keyed_check(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        for probe in ([], [1], "x", 3, True):
            raw = json.dumps({"state": "probing", "probe": probe, "streak": []})
            with self.subTest(probe=probe):
                path.write_text(raw)
                self.assertEqual(rb.validate(), 2)
                self.assertEqual(rb.blocked("g"), 2)
                with self.assertRaises(ValueError):
                    rb.check("a", golden="g")
                self.assertEqual(path.read_text(), raw)
        path.write_text(json.dumps({"state": "probing", "probe": None, "streak": []}))
        self.assertEqual(rb.validate(), 0)

    def test_a_disabled_breaker_reports_blocked_lookup_as_allowed(self) -> None:
        with mock.patch.dict(os.environ, {"TARTCI_RUNNER_BREAKER": "0"}):
            self.assertEqual(rb.main(["blocked", "--golden", "g"]), 3)

    def test_malformed_evidence_and_duplicate_members_hold_admission(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        blocks = '{"g": {"version": "2.336.0", "at": "2026-12-09T00:00:00Z"}}'
        raws = [json.dumps({"state": "closed", "evidence": evidence})
                for evidence in (7, "x", {}, [1], ["g"], [None])]
        raws.append('{"state": "closed", "deprecated_blocks": %s, "deprecated_blocks": {}}' % blocks)
        raws.append('{"state": "closed", "state": "open", "streak": []}')
        for raw in raws:
            with self.subTest(raw=raw):
                path.write_text(raw)
                self.assertEqual(rb.validate(), 2)
                self.assertEqual(rb.blocked("g"), 2)
                with self.assertRaises(ValueError):
                    rb.check("a", golden="g")
                self.assertEqual(path.read_text(), raw)
        path.write_text(json.dumps({"state": "closed", "evidence": [{"vm": "a"}]}))
        self.assertEqual(rb.validate(), 2)

    def test_malformed_trips_and_failed_probes_hold_admission(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        for extra in ({"deprecated_blocks": {"other": "2.336.0"}}, {"deprecated_blocks": {"o": None}},
                      {"probe": {"lane": "a", "granted_at": "soon"}}, {"probe": {"granted_at": True}},
                      {"trips": 3}, {"trips": {}}, {"failed_probes": "2"}, {"failed_probes": []},
                      {"failed_probes": True},
                      {"opened_at": "soon"}, {"opened_at": True}, {"next_probe_at": "soon"},
                      {"next_probe_at": []}):
            raw = json.dumps({"state": "probing", "streak": [], **extra})
            with self.subTest(extra=extra):
                path.write_text(raw)
                self.assertEqual(rb.validate(), 2)
                self.assertEqual(rb.blocked("g"), 2)
                with self.assertRaises(ValueError):
                    rb.check("a", golden="g")
                self.assertEqual(path.read_text(), raw)

    def test_every_reader_and_writer_rejects_each_nested_schema_fixture(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        fixtures = (
            {"streak": [{"vm": "v"}]},
            {"deprecated_streak": [{"vm": "v", "lane": "l", "golden": "g", "version": "1"}]},
            {"deprecated_blocks": {"g": {"version": "1"}}},
            {"evidence": [{"vm": "v", "lane": "l", "at": 1}]},
            {"trips": [{"at": "now"}]},
            {"probe": {"lane": "l"}},
            {"drain": {"by_breaker": "yes"}},
            {"cooldown_s": "1800"},
            {"failed_probes": True},
        )
        for extra in fixtures:
            raw = json.dumps({"state": "closed", **extra})
            with self.subTest(extra=extra):
                path.write_text(raw)
                self.assertEqual(rb.validate(), 2)
                self.assertEqual(rb.blocked("g"), 2)
                self.assertEqual(rb.main(["status", "--json"]), 2)
                with self.assertRaises(ValueError):
                    rb.check("lane", golden="g")
                with self.assertRaises(ValueError):
                    rb.record("runner_not_deprecated", "lane", "vm", None, golden="g")
                self.assertEqual(path.read_text(), raw)

    def test_unkeyed_check_reads_malformed_state_as_closed_without_rewriting_it(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        raw = json.dumps({"state": "closed", "trips": [{"at": "t"}],
                          "deprecated_blocks": {"g": {"version": "1"}}})
        path.write_text(raw)
        self.assertEqual(rb.validate(), 2)
        result = rb.check("lane")
        self.assertEqual(result["action"], "boot")
        self.assertEqual(path.read_text(), raw)

    def test_unkeyed_check_reports_malformed_state_as_an_event(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"state": "closed", "trips": [{"at": "t"}]}))
        names = [name for name, _ in rb.check("lane")["events"]]
        self.assertIn("runner_breaker_state_invalid", names)
        path.write_text(json.dumps({"state": "closed"}))
        self.assertEqual(rb.check("lane")["events"], [])

    def test_connectivity_writers_refuse_malformed_state_and_keep_it(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        raw = json.dumps({"state": "open", "evidence": [{"vm": "v"}]})
        path.write_text(raw)
        for call in (lambda: rb.tick("draining"), lambda: rb.drained(0, "ok"),
                     lambda: rb.operator("on", False), lambda: rb.operator("undrain", True)):
            with self.assertRaises(ValueError):
                call()
        self.assertEqual(path.read_text(), raw)

    def test_pool_undrain_resets_a_malformed_state_file(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"state": "open", "evidence": [{"vm": "v"}]}))
        self.assertEqual(rb.validate(), 2)
        rb.operator("undrain", False)
        self.assertEqual(rb.validate(), 0)
        self.assertEqual(rb.read_state()["state"], "closed")

    def test_status_rejects_malformed_nested_state_like_other_readers(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        for extra in ({"deprecated_blocks": {"other": "2.336.0"}}, {"deprecated_blocks": {"o": None}},
                      {"deprecated_blocks": []}, {"evidence": ["vm-a"]}, {"evidence": 3},
                      {"deprecated_streak": ["x"]}, {"trips": 3},
                      {"state": "open", "opened_at": "soon"},
                      {"state": "open", "next_probe_at": []},
                      {"state": "probing", "probe": ["lane"]},
                      {"state": "probing", "failed_probes": "2"}):
            raw = json.dumps({"state": "closed", "streak": [], **extra})
            with self.subTest(extra=extra):
                path.write_text(raw)
                for argv in (["status"], ["status", "--json"]):
                    self.assertEqual(rb.main(argv), 2)
                with self.assertRaises(ValueError):
                    rb.status()
                self.assertEqual(rb.blocked("g"), 2)
                self.assertEqual(path.read_text(), raw)

    def test_status_rejects_nonfinite_timestamps_like_other_readers(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        for raw in ('{"state":"open","streak":[],"opened_at":NaN}',
                    '{"state":"open","streak":[],"next_probe_at":Infinity}',
                    '{"state":"open","streak":[],"opened_at":-Infinity}',
                    '{"state":"open","streak":[],"next_probe_at":1e999}',
                    '{"state":"probing","streak":[],"probe":{"granted_at":NaN}}',
                    '{"state":"open","streak":[],"opened_at":1' + "0" * 400 + '}',
                    '{"state":"open","streak":[],"opened_at":1e20}',
                    '{"state":"open","streak":[],"next_probe_at":-1e20}',
                    '{"state":"probing","streak":[],"probe":{"granted_at":1e20}}'):
            with self.subTest(raw=raw):
                path.write_text(raw)
                for argv in (["status"], ["status", "--json"]):
                    self.assertEqual(rb.main(argv), 2)
                with self.assertRaises(ValueError):
                    rb.status()
                self.assertEqual(rb.blocked("g"), 2)
                self.assertEqual(rb.validate(), 2)
                self.assertEqual(path.read_text(), raw)

    def test_open_state_with_a_nonnumeric_timestamp_refuses_keyed_admission(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        raw = json.dumps({"state": "open", "opened_at": "soon", "streak": []})
        path.write_text(raw)
        self.assertEqual(rb.validate(), 2)
        self.assertEqual(rb.blocked("g"), 2)
        with self.assertRaises(ValueError):
            rb.check("a", golden="g")
        self.assertEqual(path.read_text(), raw)

    def test_validate_and_blocked_reject_what_locked_admission_rejects(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        for raw in ('{"state":"closed","deprecated_blocks":{"g":{}},"extra":NaN}',
                    '{"state":"closed","deprecated_blocks":{"g":{}},"extra":Infinity}',
                    '{"state":"closed","deprecated_blocks":{"g":{}},"extra":1e309}'):
            with self.subTest(raw=raw):
                path.write_text(raw)
                with mock.patch("sys.stdout"):
                    self.assertEqual(rb.main(["validate"]), 2)
                self.assertEqual(rb.blocked("g"), 2)
                with self.assertRaises(ValueError):
                    rb.check("a", golden="g")
                self.assertEqual(path.read_text(), raw)

    def test_golden_outcome_recording_preserves_state_it_cannot_read(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        for raw in ('{"state":"closed","deprecated_blocks":{"other":{}},"x":NaN}',
                    '{"state":"closed","deprecated_blocks":[]}', "{nope"):
            for outcome in ("runner_not_deprecated", "runner_version_deprecated"):
                with self.subTest(raw=raw, outcome=outcome):
                    path.write_text(raw)
                    with self.assertRaises(ValueError):
                        rb.record(outcome, "a", "vm1", None, golden="g", version="2.1.0")
                    self.assertEqual(path.read_text(), raw)

    def test_deeply_nested_json_is_unreadable_to_both_breaker_commands(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        depth = sys.getrecursionlimit() + 100
        raw = "[" * depth + "0" + "]" * depth
        path.write_text(raw)
        for command in (("blocked", "--golden", "g"), ("validate",)):
            with self.subTest(command=command):
                result = subprocess.run([sys.executable, str(ROOT / "scripts/runner_breaker.py"),
                                         *command], capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(path.read_text(), raw)

    def test_validate_zero_means_the_documented_status_inventory_reads(self) -> None:
        directory = self.tmp / "b"
        directory.mkdir()
        path = directory / "breaker.json"
        blocks = {"g": {"version": "2.336.0", "at": "2026-12-09T00:00:00Z"}}
        cases = [
            {"state": "closed", "deprecated_blocks": blocks, "evidence": 7},
            {"state": "closed", "deprecated_blocks": {"g": "2.336.0"}},
            {"state": "closed", "deprecated_blocks": blocks, "trips": 3},
            {"state": "open", "deprecated_blocks": blocks, "opened_at": "soon"},
            {"state": "closed", "deprecated_streak": ["g"]},
            {"state": "closed", "deprecated_blocks": blocks},
        ]
        for value in cases:
            with self.subTest(value=value):
                path.write_text(json.dumps(value))
                with mock.patch("sys.stdout"):
                    code = rb.main(["validate"])
                if code == 0:
                    # The runbook's next step: it must list the blocks.
                    with mock.patch("sys.stdout") as out:
                        self.assertEqual(rb.main(["status", "--json"]), 0)
                    printed = "".join(c.args[0] for c in out.write.call_args_list)
                    self.assertEqual(json.loads(printed)["deprecated_blocks"], blocks)
                else:
                    self.assertEqual(code, 2)
        path.write_text(json.dumps(cases[0]))
        with mock.patch("sys.stdout"):
            self.assertEqual(rb.main(["validate"]), 2)  # the reviewer's case
        # A row the outcome writers would call .get() on must fail validation.
        path.write_text(json.dumps({"state": "closed", "deprecated_streak": ["g"]}))
        with mock.patch("sys.stdout"):
            self.assertEqual(rb.main(["validate"]), 2)
        path.write_text(json.dumps(cases[-1]))
        with mock.patch("sys.stdout"):
            self.assertEqual(rb.main(["validate"]), 0)


class RecoveryTests(BreakerTestCase):
    def trip(self) -> None:
        for at in (0, 400, 800):
            self.fail_vm(at)
        self.assertEqual(self.state()["state"], "open")

    def test_after_the_cooldown_one_lane_probes_and_the_rest_wait(self) -> None:
        self.trip()
        self.assertEqual(rb.check("a", now=900)["action"], "backoff")
        due = 800 + rb.COOLDOWN_SECS
        self.assertEqual(rb.check("a", now=due)["action"], "probe")
        self.assertEqual(rb.check("b", now=due + 1)["action"], "backoff")

    def test_a_probe_that_connects_closes_it(self) -> None:
        self.trip()
        due = 800 + rb.COOLDOWN_SECS
        rb.check("a", now=due)
        result = rb.record("connected", "a", "probe-vm", None, now=due + 90)
        self.assertEqual(result["events"][0][0], "runner_reachable")
        self.assertEqual(self.state()["state"], "closed")
        self.assertEqual(rb.check("b", now=due + 91)["action"], "boot")

    def failed_probe_cooldown(self) -> int:
        self.trip()
        due = 800 + rb.COOLDOWN_SECS
        rb.check("a", now=due)
        result = self.fail_vm(due + 200, lane="a", vm="probe-vm")
        self.assertTrue(result["tripped"], "the probe lane drains the host again")
        state = self.state()
        self.assertEqual(state["state"], "open")
        return state["cooldown_s"]

    def test_a_failed_probe_on_a_core_host_keeps_the_fixed_cooldown(self) -> None:
        # A fleet-wide GitHub incident must not leave core hosts idle for hours
        # after it ends.
        self.assertEqual(self.failed_probe_cooldown(), rb.COOLDOWN_SECS)

    def test_a_failed_probe_on_an_overflow_host_doubles_the_cooldown(self) -> None:
        os.environ["TARTCI_HOST_OVERFLOW"] = "1"
        self.assertEqual(self.failed_probe_cooldown(), 2 * rb.COOLDOWN_SECS)

    def test_a_failed_probe_on_an_away_host_doubles_the_cooldown(self) -> None:
        (self.tmp / "host-mode").write_text("away\n")
        self.assertEqual(self.failed_probe_cooldown(), 2 * rb.COOLDOWN_SECS)

    def test_a_vm_that_was_running_when_it_opened_adds_evidence_only(self) -> None:
        self.trip()
        result = self.fail_vm(900, lane="other", vm="late")
        self.assertFalse(result["tripped"])
        self.assertEqual(self.state()["state"], "open")

    def test_a_cancelled_probe_frees_the_turn(self) -> None:
        self.trip()
        due = 800 + rb.COOLDOWN_SECS
        rb.check("a", now=due)
        rb.cancel("a", "no_demand")
        self.assertEqual(rb.check("b", now=due + 5)["action"], "probe")

    def test_an_unreported_probe_frees_the_turn(self) -> None:
        self.trip()
        due = 800 + rb.COOLDOWN_SECS
        rb.check("a", now=due)
        self.assertEqual(rb.check("b", now=due + rb.PROBE_REPORT_SECS + 1)["action"], "probe")

    def test_tick_undrains_only_its_own_drain_once_the_cooldown_is_over(self) -> None:
        self.trip()
        due = 800 + rb.COOLDOWN_SECS
        self.assertEqual(rb.tick("draining", now=due - 1)["action"], "wait")
        self.assertEqual(rb.tick("on", now=due)["action"], "wait", "nothing to undrain")
        self.assertEqual(rb.tick("draining", now=due)["action"], "undrain")
        self.assertEqual(self.state()["state"], "probing")
        # The undrain did not land: ask again. Once it lands, never again.
        self.assertEqual(rb.tick("draining", now=due + 30)["action"], "undrain")
        rb.operator("undrain", self_call=True)
        self.assertEqual(self.state()["state"], "probing")
        self.assertEqual(rb.tick("draining", now=due + 60)["action"], "wait")

    def test_a_refused_drain_is_not_the_breakers_to_lift(self) -> None:
        self.trip()
        rb.drained(11, "capacity floor: last serving host")
        self.assertEqual(rb.tick("draining", now=10 ** 9)["action"], "wait")
        # It still holds lanes by itself and probes after the cooldown.
        self.assertEqual(rb.check("a", now=900)["action"], "backoff")
        self.assertEqual(rb.check("a", now=800 + rb.COOLDOWN_SECS)["action"], "probe")

    def test_operator_actions(self) -> None:
        self.trip()
        rb.operator("drain", self_call=False)
        self.assertFalse(self.state()["drain"]["by_breaker"])
        rb.operator("on", self_call=False)
        self.assertEqual(self.state()["state"], "probing")
        rb.operator("undrain", self_call=False)
        self.assertEqual(self.state()["state"], "closed")

    def test_status_names_the_reason_and_the_evidence(self) -> None:
        self.trip()
        value = rb.status()
        self.assertEqual(value["reason"], "runner_unreachable")
        self.assertEqual(len(value["evidence"]), 3)
        self.assertEqual(value["claims_withheld"], "runner_unreachable_open")
        self.assertIn("tartci pool undrain", rb.human(value))


class LibraryTests(BreakerTestCase):
    """runner-breaker.lib.sh against the real breaker."""

    def shell(self, body: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        events = self.tmp / "events"
        pool_log = self.tmp / "pool.log"
        fake_pool = self.tmp / "fake-tartci"
        fake_pool.write_text(f"#!/bin/bash\necho \"$* self=$TARTCI_RUNNER_BREAKER_SELF\" >>{pool_log}\n"
                             "exit ${FAKE_POOL_RC:-0}\n")
        fake_pool.chmod(0o755)
        script = (
            "set -uo pipefail\n"
            f"TARTCI_ROOT={str(ROOT)!r}\n"
            f"event(){{ echo \"$1 $2\" >>{str(events)!r}; }}\n"
            "note(){ :; }\n"
            "tartci_pool_read_state(){ echo \"${FAKE_POOL_STATE:-on}\"; }\n"
            f"source {str(LIB)!r}\n" + body
        )
        env = {**os.environ, "TARTCI_RUNNER_BREAKER_POOL_CMD": str(fake_pool),
               "TARTCI_QUEUE_LANE_ID": "m5-vellum-gate", **(extra_env or {})}
        return subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True,
                              env=env, check=False, timeout=60)

    M5_LOG = "TARTCI_AQUA live-ok uid=501\nTARTCI_DIAG aqua-runner-shell uid=501\n"
    RSYNC_LOG = ("rsync: [sender] link_stat \"/Volumes/My Shared Files/fetchcontent/x\" failed\n"
                 "tartci: FetchContent seed changed during three hydration attempts\n")

    def test_the_startup_cap_with_the_runner_shell_up_is_recorded(self) -> None:
        log = self.tmp / "runner.log"
        log.write_text(self.M5_LOG)
        self.shell(f"tartci_runner_breaker_launched\ntartci_runner_breaker_startup_timeout\n"
                   f"tartci_runner_breaker_listener_done vm1 {log}\n")
        self.assertEqual([row["vm"] for row in self.state()["streak"]], ["vm1"])

    def test_a_refused_breaker_call_is_reported_not_silent(self) -> None:
        path = self.tmp / "b" / "breaker.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"state": "open", "evidence": [{"vm": "v"}]}))
        log = self.tmp / "runner.log"
        log.write_text("Connected to GitHub\n")
        self.shell("tartci_runner_breaker_launched\n"
                   f"tartci_runner_breaker_watch vm1 {log}\n")
        self.assertIn("runner_breaker_call_failed command=record", (self.tmp / "events").read_text())

    def test_the_startup_cap_without_the_runner_shell_is_not_evidence(self) -> None:
        # m5studio's timeouts hung in guest prep on the shared mount.
        log = self.tmp / "runner.log"
        log.write_text("TARTCI_AQUA live-ok uid=501\n")
        self.shell(f"tartci_runner_breaker_launched\ntartci_runner_breaker_startup_timeout\n"
                   f"tartci_runner_breaker_listener_done vm1 {log}\n")
        self.assertEqual(self.state()["streak"], [])

    def test_other_unconnected_exits_record_nothing_and_cancel_the_probe(self) -> None:
        # Guest prep rsync failure (rc=1), an idle retarget, a stale heartbeat:
        # the runner shell is up or not, but the startup cap never fired.
        for at in (0, 400, 800):
            self.fail_vm(at)
        state = self.state()
        state["next_probe_at"] = 0
        (self.tmp / "b" / "breaker.json").write_text(json.dumps(state))
        log = self.tmp / "runner.log"
        log.write_text(self.M5_LOG + self.RSYNC_LOG)
        proc = self.shell(f"tartci_runner_breaker_check; echo probe=$RUNNER_BREAKER_PROBE\n"
                          f"tartci_runner_breaker_launched\n"
                          f"tartci_runner_breaker_listener_done vm1 {log}\n"
                          "echo after=$RUNNER_BREAKER_PROBE\ntartci_runner_breaker_after_run\n")
        self.assertIn("probe=1", proc.stdout)
        self.assertIn("after=1", proc.stdout, "the probe turn is left for after_run to cancel")
        state = self.state()
        self.assertIsNone(state["probe"])
        self.assertEqual(state["failed_probes"], 0, "not counted as a failed probe")
        self.assertIn("result=cancelled", (self.tmp / "events").read_text())

    def test_three_guest_prep_failures_over_eleven_minutes_change_nothing(self) -> None:
        # m5studio 2026-11-25 23:26-23:37Z: VMs -6, -7, -8 died at guest prep,
        # 661 s apart end to end, while a sibling ran a job.
        log = self.tmp / "runner.log"
        log.write_text(self.RSYNC_LOG)
        body = "".join(f"tartci_runner_breaker_launched\n"
                       f"tartci_runner_breaker_listener_done m5studio-pulp-gate-01-19854-{n} {log}\n"
                       "tartci_runner_breaker_after_run\n" for n in (6, 7, 8))
        self.shell(body, {"TARTCI_RUNNER_BREAKER_SPAN_SECS": "0",
                          "TARTCI_RUNNER_BREAKER_COLLAPSE_SECS": "0"})
        state = self.state()
        self.assertEqual((state["state"], state["streak"]), ("closed", []))
        self.assertIsNone(rb.claims_withheld(state))
        self.assertFalse((self.tmp / "pool.log").exists())

    def test_a_connected_runner_is_not_evidence(self) -> None:
        log = self.tmp / "runner.log"
        log.write_text("√ Connected to GitHub\n")
        self.shell(f"tartci_runner_breaker_launched\n"
                   f"tartci_runner_breaker_listener_done vm1 {log}\n")
        self.assertEqual(self.state()["streak"], [])
        self.assertTrue(self.state().get("last_connected_at"))

    def test_a_runner_never_launched_is_not_evidence(self) -> None:
        # JIT stream failure, mint failure, no address: not this signature.
        self.shell("tartci_runner_breaker_listener_done vm1 /nonexistent\n")
        self.assertEqual(self.state()["streak"], [])

    def trip_body(self, log: Path) -> str:
        log.write_text(self.M5_LOG)
        os.environ["TARTCI_RUNNER_BREAKER_SPAN_SECS"] = "0"
        os.environ["TARTCI_RUNNER_BREAKER_COLLAPSE_SECS"] = "0"
        return "".join(f"tartci_runner_breaker_launched\ntartci_runner_breaker_startup_timeout\n"
                       f"tartci_runner_breaker_listener_done vm{n} {log}\n"
                       "tartci_runner_breaker_after_run\n" for n in range(3))

    def test_an_operator_drain_before_the_trip_is_never_adopted(self) -> None:
        proc = self.shell(self.trip_body(self.tmp / "runner.log"), {"FAKE_POOL_STATE": "draining"})
        self.assertFalse((self.tmp / "pool.log").exists(), proc.stderr)
        state = self.state()
        self.assertEqual(state["state"], "open")
        self.assertEqual(state["drain"]["rc"], 5)
        self.assertFalse(state["drain"]["by_breaker"])
        self.assertEqual(rb.tick("draining", now=10 ** 12)["action"], "wait",
                         "the breaker never undrains a drain it did not make")

    def test_the_record_that_trips_it_drains_the_host_after_the_vm(self) -> None:
        log = self.tmp / "runner.log"
        body = self.trip_body(log)
        proc = self.shell(body)
        self.assertEqual((self.tmp / "pool.log").read_text(), "pool drain self=1\n", proc.stderr)
        self.assertEqual(self.state()["drain"]["rc"], 0)
        events = (self.tmp / "events").read_text()
        self.assertIn("runner_unreachable cause=streak", events)
        self.assertIn("runner_unreachable_drain rc=0", events)
        check = self.shell("tartci_runner_breaker_check; echo \"rc=$? backoff=$RUNNER_BREAKER_BACKOFF\"\n")
        self.assertIn("rc=75 backoff=1", check.stdout)

    def test_a_refused_drain_is_recorded_and_the_breaker_still_holds(self) -> None:
        log = self.tmp / "runner.log"
        body = self.trip_body(log)
        self.shell(body, {"FAKE_POOL_RC": "11"})
        self.assertEqual(self.state()["drain"]["rc"], 11)
        self.assertFalse(self.state()["drain"]["by_breaker"])
        check = self.shell("tartci_runner_breaker_check; echo \"rc=$?\"\n")
        self.assertIn("rc=75", check.stdout)

    def test_the_tick_undrains_through_the_pool_command(self) -> None:
        for at in (0, 400, 800):
            self.fail_vm(at)
        state = self.state()
        state["next_probe_at"] = 0
        (self.tmp / "b" / "breaker.json").write_text(json.dumps(state))
        self.shell("tartci_runner_breaker_tick\n", {"FAKE_POOL_STATE": "draining"})
        self.assertEqual((self.tmp / "pool.log").read_text(), "pool undrain self=1\n")

    def test_an_unreported_probe_is_cancelled_after_the_run(self) -> None:
        for at in (0, 400, 800):
            self.fail_vm(at)
        state = self.state()
        state["next_probe_at"] = 0
        (self.tmp / "b" / "breaker.json").write_text(json.dumps(state))
        proc = self.shell("tartci_runner_breaker_check; echo probe=$RUNNER_BREAKER_PROBE\n"
                          "tartci_runner_breaker_after_run\n")
        self.assertIn("probe=1", proc.stdout)
        self.assertIsNone(self.state()["probe"])

    def test_disabled_never_backs_off(self) -> None:
        for at in (0, 400, 800):
            self.fail_vm(at)
        proc = self.shell("tartci_runner_breaker_check; echo \"rc=$?\"\n",
                          {"TARTCI_RUNNER_BREAKER": "0"})
        self.assertIn("rc=0", proc.stdout)


class ListenerTests(BreakerTestCase):
    """runner.sh's own listener, against a fake guest, feeds the breaker."""

    PRELUDE = (f"TARTCI_ROOT={str(ROOT)!r}\nTARTCI_QUEUE_LANE_ID=m5-vellum-gate\n"
               f"source {str(LIB)!r}\n"
               # What run_one does once the listener returns.
               "trap 'tartci_runner_breaker_listener_done vm1 \"$STATE_DIR/vm1.actions-runner.log\"' EXIT\n")

    def test_the_m5_signature_counts(self) -> None:
        # The exact m5 runner log: the aqua shell started, nothing after.
        listener = Listener(self, "echo 'TARTCI_AQUA live-ok uid=501'\n"
                                  "echo 'TARTCI_DIAG aqua-runner-shell uid=501'\nexec sleep 300\n")
        result, _ = listener.run(stale=600, idle=4, cap=6, prelude=self.PRELUDE)
        self.assertIn("rc=124", result.stdout, result.stderr)
        self.assertIn("never_listening=1", listener.event_text())
        self.assertEqual([row["vm"] for row in self.state()["streak"]], ["vm1"])

    def test_a_guest_prep_failure_is_not_evidence(self) -> None:
        listener = Listener(self, "echo 'TARTCI_AQUA live-ok uid=501'\n"
                                  "echo 'rsync: link_stat \"/Volumes/My Shared Files/fetchcontent/x\" failed' >&2\n"
                                  "echo 'tartci: FetchContent seed changed during three hydration attempts' >&2\n"
                                  "exit 1\n")
        result, _ = listener.run(stale=600, idle=4, cap=60, prelude=self.PRELUDE)
        self.assertIn("rc=1", result.stdout, result.stderr)
        self.assertEqual(self.state()["streak"], [])

    def test_a_runner_that_connects_is_not_evidence(self) -> None:
        # Control, same instrument: only the guest's output differs.
        listener = Listener(self, "echo '\u221a Connected to GitHub'\n"
                                  "echo 'Listening for Jobs'\nexec sleep 300\n")
        result, _ = listener.run(stale=600, idle=4, cap=60, prelude=self.PRELUDE)
        self.assertIn("rc=124", result.stdout, result.stderr)
        self.assertEqual(self.state()["streak"], [])
        self.assertTrue(self.state().get("last_connected_at"))

    def test_a_connect_clears_an_existing_streak_while_the_runner_waits(self) -> None:
        self.fail_vm(0)
        listener = Listener(self, "echo 'Listening for Jobs'\nexec sleep 300\n")
        listener.run(stale=600, idle=4, cap=60, prelude=self.PRELUDE)
        self.assertEqual(self.state()["streak"], [])

    def test_the_listener_marks_the_launch(self) -> None:
        source = RUNNER.read_text()
        body = source[source.index("run_runner_until_done_unlayered(){"):]
        body = body[:body.index("\n}\n")]
        self.assertIn("tartci_runner_breaker_launched", body)
        self.assertIn('tartci_runner_breaker_watch "$vm" "$runner_log"', body)


class RunnerWiringTests(unittest.TestCase):
    """Where run_one consults the breaker, relative to the job claim."""

    def test_the_breaker_is_checked_before_the_job_claim(self) -> None:
        source = RUNNER.read_text()
        check = source.index("if ! tartci_runner_breaker_check; then")
        claim = source.index('tartci_job_claim_acquire "$vm" "$selected_labels" "$selected_tier" \\\n'
                             '    "${CURRENT_SELECTED_QUEUED:-}"')
        self.assertLess(check, claim)

    def test_every_run_one_caller_runs_the_after_run_hook(self) -> None:
        source = RUNNER.read_text()
        calls = [line for line in source.splitlines()
                 if line.strip().startswith("run_one ") and "|| run_rc=$?" in line]
        self.assertEqual(len(calls), 2)
        self.assertEqual(source.count("|| tartci_runner_breaker_after_run\n"), 2)

    def test_the_drained_admission_gate_ticks_the_breaker(self) -> None:
        source = RUNNER.read_text()
        gate = source.index('note "pool $(tartci_pool_read_state) — no new macOS admission; waiting ${POLL}s"')
        self.assertIn("tartci_runner_breaker_tick", source[gate:gate + 400])

    def test_linux_runner_checks_breaker_before_boot(self) -> None:
        source = LINUX_RUNNER.read_text()
        self.assertIn("runner_version_deprecated", source)
        self.assertLess(source.index("linux_runner_breaker_check || return 75"),
                        source.index('tart clone "$GOLDEN" "$vm"'))


if __name__ == "__main__":
    unittest.main()

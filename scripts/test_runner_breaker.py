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


class BreakerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.dict(os.environ, {"TARTCI_RUNNER_BREAKER_DIR": str(self.tmp / "b")})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("TARTCI_RUNNER_BREAKER", "TARTCI_RUNNER_BREAKER_K",
                     "TARTCI_RUNNER_BREAKER_SPAN_SECS", "TARTCI_RUNNER_BREAKER_COOLDOWN_SECS"):
            os.environ.pop(name, None)

    def fail_vm(self, at: float, lane: str = "lane-a", vm: str = "vm") -> dict:
        return rb.record("never_connected", lane, vm, None, now=at)

    def state(self) -> dict:
        return rb.read_state()


class TripTests(BreakerTestCase):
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

    def test_three_lanes_failing_in_one_blip_do_not_trip_it(self) -> None:
        # One two-minute network blip that three lanes booted into is one event.
        for at, lane in ((0, "a"), (20, "b"), (45, "c")):
            self.assertFalse(self.fail_vm(at, lane=lane)["tripped"])
        self.assertEqual(self.state()["state"], "closed")
        self.assertEqual(rb.check("a", now=50)["action"], "boot")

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

    def test_a_failed_probe_reopens_it_with_a_longer_cooldown(self) -> None:
        self.trip()
        due = 800 + rb.COOLDOWN_SECS
        rb.check("a", now=due)
        result = self.fail_vm(due + 200, lane="a", vm="probe-vm")
        self.assertTrue(result["tripped"], "the probe lane drains the host again")
        state = self.state()
        self.assertEqual(state["state"], "open")
        self.assertEqual(state["cooldown_s"], 2 * rb.COOLDOWN_SECS)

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

    def test_a_launched_runner_that_never_connected_is_recorded(self) -> None:
        log = self.tmp / "runner.log"
        log.write_text("TARTCI_AQUA live-ok uid=501\nTARTCI_DIAG aqua-runner-shell uid=501\n")
        self.shell(f"tartci_runner_breaker_launched\n"
                   f"tartci_runner_breaker_listener_done vm1 {log}\n")
        self.assertEqual([row["vm"] for row in self.state()["streak"]], ["vm1"])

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

    def test_the_record_that_trips_it_drains_the_host_after_the_vm(self) -> None:
        log = self.tmp / "runner.log"
        log.write_text("")
        os.environ["TARTCI_RUNNER_BREAKER_SPAN_SECS"] = "0"
        body = "".join(f"tartci_runner_breaker_launched\n"
                       f"tartci_runner_breaker_listener_done vm{n} {log}\n"
                       "tartci_runner_breaker_after_run\n" for n in range(3))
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
        log.write_text("")
        os.environ["TARTCI_RUNNER_BREAKER_SPAN_SECS"] = "0"
        body = "".join(f"tartci_runner_breaker_launched\n"
                       f"tartci_runner_breaker_listener_done vm{n} {log}\n"
                       "tartci_runner_breaker_after_run\n" for n in range(3))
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


if __name__ == "__main__":
    unittest.main()

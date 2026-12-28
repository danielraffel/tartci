#!/usr/bin/env python3
"""Slot priority while a lane cannot show its merge-group job.

Two ways a merge-group job lost its place on a host to a job queued after it:

* a lane that began waiting for cores straight after a job had no intent,
  because only the scan it never reached wrote one;
* a lane that selects a short job first was ranked by that job (`other`)
  although a merge-group job was next in its own queue.

The tests run the supervisor's own loop text, cut from runner.sh, under macOS
/bin/bash 3.2, with the real ranker and lease store and a stubbed scan that
writes the detail file the real one does.

Compatible with the hosts' Python 3.9.
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import slot_demand  # noqa: E402
import slot_priority  # noqa: E402
from test_fair_share import runner_function  # noqa: E402
from test_slot_priority import BASH32, LIB, RUNNER, SLOT, Base, ago  # noqa: E402

SHORT = "example-journey"
MERGE = "example-build-merge-group"
PR = "example-build"
SHORT_JOBS = "Proof|journey"
FUNCTIONS = ("tier_workflow_args", "tier_force_once", "select_work", "next_selection",
             "fair_share_hold_probe", "rank_selection", "slot_priority_wait_scan",
             "fair_share_demand_probe", "fair_share_detail_file",
             "selection_has_merge_group_demand", "yield_labels_for_selection")


def cut(start: str, end: str) -> str:
    """The supervisor loop's text from `start` up to (not including) `end`."""
    body = RUNNER.read_text(encoding="utf-8")
    at = body.index(start)
    return body[at:body.index(end, at)]


def defined(name: str) -> str:
    try:
        return runner_function(name)
    except AssertionError:
        return ""


def job(event: str, queued: int, short: bool = False) -> tuple:
    return event, queued, short


class LoopTests(Base):
    """A lane with a short, a merge-group and (optionally) a PR class."""

    def detail(self, jobs: tuple) -> dict:
        found = slot_demand.DemandDetail(short_jobs=slot_demand.parse_short_jobs(SHORT_JOBS))
        for number, (event, queued, short) in enumerate(jobs):
            found.add({"event": event, "id": number, "name": "Proof", "created_at": ago(queued)},
                      {"id": number, "name": "journey" if short else "build",
                       "created_at": ago(queued)})
        return found.as_dict()

    def lane(self, body: str, *, tiers: tuple = (SHORT, MERGE), queue: dict | None = None,
             preset: str = "", mode: str = "on", short_jobs: str = SHORT_JOBS) -> str:
        if not Path(BASH32).exists():
            self.skipTest("no /bin/bash")
        state, fixtures = self.root / "state", self.root / "queue"
        state.mkdir(exist_ok=True)
        fixtures.mkdir(exist_ok=True)
        self.scans = self.root / "scans.log"
        self.events = self.root / "events.log"
        self.scans.write_text("")
        for tier, jobs in (queue or {}).items():
            (fixtures / tier).write_text("ERR" if jobs is None else str(len(jobs)))
            if jobs is not None:
                (fixtures / f"{tier}.json").write_text(json.dumps(self.detail(jobs)))
        script = f"""
set -euo pipefail
TARTCI_ROOT={str(ROOT)!r}; STATE_DIR={str(state)!r}
RUNNER_NAME=lane-r; SLOT=1; REPO=example/a; TARTCI_QUEUE_LANE_ID=me-lane; POLL=0
LABELS=self-hosted,x; ASSIGNMENT_MODE=legacy; WORKFLOW_TIERS=configured
SCAN_REFRESH_NEXT=0; SCAN_REFRESH_RUN=""; FAIR_SHARE_HOLD_PROBE_AT=0
TIER_LABELS_CONFIG=$'{chr(10).join(tiers)}'
TARTCI_SHORT_JOBS={short_jobs!r}
YIELD_LABELS=wide; YIELD_LABELS_MERGE_GROUP=narrow; YIELD_LABELS_RELEASE=""
YIELD_MAX_WAIT=0; WARM_VM=""; TARTCI_FAIR_DEMAND_SINCE=1; FAIR_SHARE_PROBE_AT=0
SLOT_WAIT_SCAN_AT=0; LEASE_WAIT_SELECTION=""; SLOT_RANK_LABELS=""; SLOT_RANK_TIER=0
LEASE_FIT_LAST_VERDICT=not_now
event(){{ printf '%s|%s\\n' "$1" "${{2:-}}" >> {str(self.events)!r}; }}
note(){{ :; }}; heartbeat(){{ :; }}; sleep(){{ :; }}
tartci_heartbeat_keepalive_start(){{ :; }}; tartci_heartbeat_keepalive_stop(){{ :; }}
tartci_vm_lease_waiter_hold(){{ :; }}; tartci_fair_share_wait(){{ :; }}
tartci_fair_share_enabled(){{ return 1; }}; tartci_fair_share_demand_seen(){{ :; }}
tartci_lease_fit_gate(){{ return 1; }}
runner_group_id_for_tier(){{ echo 1; }}; jit_admission_denied(){{ return 1; }}
tartci_profile_value(){{ echo off; }}; tartci_count_reservations(){{ echo 0; }}
tartci_vm_lease_priority(){{ case "$1" in *-merge-group*) echo 110;; *) echo 100;; esac; }}
tartci_vm_lease_cores(){{ echo 1; }}; tartci_vm_lease_granted_cores(){{ echo "$1"; }}
tartci_vm_lease_mem_mb(){{ return 1; }}
tartci_positive_int_or_empty(){{ case "${{1:-}}" in ''|*[!0-9]*) return 1;; esac; [ "$1" -gt 0 ]; }}
yield_demand(){{ echo "yield=$(yield_labels_for_selection)" >&2; echo 0; }}
fair_share_note_yield_lifted(){{ :; }}; tartci_host_health_yield(){{ echo 0; }}
tartci_warm_sibling_defer(){{ return 1; }}; tartci_claim_delay_seconds(){{ echo 0; }}
source {str(ROOT / "providers/tart-macos/claim-delay.lib.sh")!r}
tartci_claim_delay_seconds(){{ echo 0; }}
source {str(LIB)!r}
tier_queued_work(){{
  echo "$1" >> {str(self.scans)!r}
  [ "${{2:-0}}" != 1 ] || : > "{state}/refreshed"
  # `newer`: the jobs are newer than the shared snapshot until a forced scan.
  [ ! -f "{fixtures}/newer" ] || [ -f "{state}/refreshed" ] || {{ echo 0; return 0; }}
  [ -f "{fixtures}/$1" ] || {{ echo 0; return 0; }}
  [ ! -f "{fixtures}/$1.json" ] \\
    || cp "{fixtures}/$1.json" "$(tartci_slot_priority_detail_file "$1")"
  cat "{fixtures}/$1"
}}
{chr(10).join(defined(name) for name in FUNCTIONS)}
lease_wait(){{
  for _ in once; do
{cut("    if ! tartci_lease_fit_gate; then", "    # The scan can outlast the heartbeat")}
  done
}}
claim(){{  # claim <cap> <running>: the loop from its selection to its claim gate
  local cap="$1" r="$2" q selected_labels selected_tier p yb hh ws sp slots_held reserved
  IFS='|' read -r q selected_labels selected_tier <<< "$(select_work)"
  for _ in once; do
{cut("    # Only probe priority demand when THIS lane", "    # PR-class yield (opt-in")}
  done
  echo "deferred=$sp"
}}
{preset}
{body}
"""
        env = {**self.env, "TARTCI_SLOT_PRIORITY": mode}
        proc = subprocess.run([BASH32, "-c", script], text=True, capture_output=True,
                              check=False, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.stderr = proc.stderr
        return proc.stdout

    def log(self) -> str:
        return self.events.read_text() if self.events.exists() else ""

    def wish(self) -> dict | None:
        path = self.store / "slot-intents.json"
        rows = json.loads(path.read_text()) if path.exists() else []
        return next((row for row in rows if row["lane"] == "me-lane"), None)


class LeaseWaitTests(LoopTests):
    def rival_line(self, queued: int) -> str:
        """Another repository's merge-group lane reaches a free slot. Asked from the
        lane's own shell: the ranker counts only intents whose owner is alive."""
        argv = [sys.executable, str(SLOT), "decide", "--store-dir", str(self.store),
                "--lane", "rival", "--repo", "example/b", "--free-slots", "1", "--cores", "1",
                "--priority", "110", "--pid", str(self.owner()), "--event-class", "merge_group",
                "--queued-at", ago(queued), "--mode", "on"]
        return " ".join(f"'{part}'" for part in argv) + " | cut -d' ' -f1\n"

    def test_a_lane_waiting_for_cores_holds_its_place_with_the_jobs_own_age(self) -> None:
        queue = {MERGE: (job("merge_group", 2000),)}
        out = self.lane("lease_wait\n" + self.rival_line(1200), queue=queue)
        self.assertEqual(out.split(), ["defer"])
        wish = self.wish()
        self.assertEqual(wish["event_class"], "merge_group")
        seen = json.loads((self.root / "queue" / f"{MERGE}.json").read_text())
        self.assertEqual(wish["queued_at"],
                         seen["classes"]["merge_group"]["oldest_run_created_at"])
        # Control, same instrument: a rival whose job is older takes the slot.
        out = self.lane("lease_wait\n" + self.rival_line(2600), queue=queue)
        self.assertEqual(out.split(), ["claim"])

    def test_both_faults_together(self) -> None:
        queue = {SHORT: (job("push", 700, True),), MERGE: (job("merge_group", 2000),)}
        out = self.lane("lease_wait\n" + self.rival_line(1200), queue=queue)
        self.assertEqual(out.split(), ["defer"])
        self.assertEqual(self.wish()["priority"], 110, "sized as the merge-group class")

    def test_no_wish_without_queued_work_or_after_a_failed_scan(self) -> None:
        for name, queue in (("empty", {}), ("failed", {MERGE: None})):
            with self.subTest(name):
                self.lane("lease_wait", queue=queue)
                self.assertIsNone(self.wish())

    def test_a_detail_file_left_by_the_last_job_is_not_demand(self) -> None:
        old = json.dumps(self.detail((job("merge_group", 2000),)))
        self.lane("lease_wait", queue={}, preset=(
            f"cat > \"$(tartci_slot_priority_detail_file {MERGE})\" <<'J'\n{old}\nJ"))
        self.assertIsNone(self.wish())

    def test_a_blocked_jit_admission_leaves_no_wish(self) -> None:
        self.lane("lease_wait", queue={MERGE: (job("merge_group", 2000),)},
                  preset="jit_admission_denied(){ return 0; }")
        self.assertIsNone(self.wish())

    def test_only_not_now_scans(self) -> None:
        for verdict in ("never", "yield", "unknown"):
            with self.subTest(verdict):
                self.lane("lease_wait", queue={MERGE: (job("merge_group", 2000),)},
                          preset=f"LEASE_FIT_LAST_VERDICT={verdict}")
                self.assertIsNone(self.wish())
                self.assertEqual(self.scans.read_text(), "")

    def test_off_scans_nothing(self) -> None:
        self.lane("lease_wait", queue={MERGE: (job("merge_group", 2000),)}, mode="off")
        self.assertEqual(self.scans.read_text(), "")
        self.assertIsNone(self.wish())

    def test_the_wait_scans_once_per_interval(self) -> None:
        queue = {MERGE: (job("merge_group", 2000),)}
        self.lane("lease_wait; lease_wait; lease_wait", queue=queue)
        self.assertEqual(self.scans.read_text().split(), [SHORT, MERGE])

    def test_a_failed_scan_is_retried_after_a_minute(self) -> None:
        out = self.lane("lease_wait; echo $(( $(date +%s) - SLOT_WAIT_SCAN_AT ))",
                        queue={MERGE: None})
        self.assertIn(int(out), range(120, 125))

    def test_a_long_wait_keeps_its_class_and_drops_a_job_that_went(self) -> None:
        # The detail is written 400 s ago, as after 400 s of waiting; the scan
        # interval has passed, so the class is read again.
        queue = {MERGE: (job("merge_group", 2000),)}
        stale = {**self.detail(queue[MERGE]), "written_at": ago(400)}
        preset = (f"cat > \"$(tartci_slot_priority_detail_file {MERGE})\" <<'J'\n"
                  f"{json.dumps(stale)}\nJ\n"
                  f"_tartci_slot_priority_mark {MERGE} 1\n"
                  "SLOT_WAIT_SCAN_AT=$(( $(date +%s) - 181 ))")
        self.lane("lease_wait", queue=queue, preset=preset)
        self.assertEqual(self.wish()["event_class"], "merge_group")
        for path in (self.root / "queue").iterdir():
            path.unlink()
        self.lane("lease_wait", queue={}, preset=(
            preset + "\n_tartci_slot_priority_decide 0 x 1 >/dev/null"))
        self.assertIsNone(self.wish())

    def test_the_fair_share_probes_scan_is_reused(self) -> None:
        self.lane("lease_wait", queue={MERGE: (job("merge_group", 2000),)}, preset=(
            "tartci_fair_share_enabled(){ return 0; }; TARTCI_FAIR_DEMAND_SINCE=0"))
        self.assertEqual(self.scans.read_text().split(), [SHORT, MERGE])
        self.assertEqual(self.wish()["event_class"], "merge_group")


class JobQueuedAsTheLastOneEndedTests(LoopTests):
    """A proof queues its journey as it ends, so the shared snapshot is older than it."""

    QUEUE = {SHORT: (job("merge_group", 30, True),)}

    def setUp(self) -> None:
        super().setUp()
        (self.root / "queue").mkdir()
        (self.root / "queue" / "newer").write_text("")

    def test_the_wait_after_a_served_job_sees_it(self) -> None:
        served = "SCAN_REFRESH_NEXT=1; SCAN_REFRESH_RUN=7"
        fair = served + "; tartci_fair_share_enabled(){ return 0; }; TARTCI_FAIR_DEMAND_SINCE=0"
        for name, preset in (("wait scan", served), ("fair-share probe first", fair)):
            with self.subTest(name):
                (self.root / "state" / "refreshed").unlink(missing_ok=True)
                self.lane("lease_wait", queue=self.QUEUE, preset=preset)
                self.assertEqual(self.wish()["event_class"], "merge_group")
        # Control, same instrument: with no job served the snapshot is trusted.
        (self.root / "state" / "refreshed").unlink()
        self.lane("lease_wait", queue=self.QUEUE, preset=(
            f"rm -f {str(self.store / 'slot-intents.json')!r}"))
        self.assertIsNone(self.wish())

    def test_the_probe_before_a_fair_share_yield_sees_it(self) -> None:
        for served, seen in ((1, 1), (0, 0)):
            with self.subTest(served=served):
                (self.root / "state" / "refreshed").unlink(missing_ok=True)
                out = self.lane("fair_share_hold_probe; echo \"$SCAN_REFRESH_NEXT\"",
                                queue=self.QUEUE, preset=f"SCAN_REFRESH_NEXT={served}")
                self.assertEqual(out.split(), ["0"])
                self.assertIn(f"fair_share_hold_probe|queued={seen} ", self.log())
                self.events.unlink()


class ShortJobTests(LoopTests):
    QUEUE = {SHORT: (job("push", 700, True),), MERGE: (job("merge_group", 2000),)}

    def claim(self, **kw) -> dict:
        self.lane("claim 2 2", **kw)
        return self.wish()

    def test_a_short_job_keeps_the_merge_groups_place_and_yield(self) -> None:
        wish = self.claim(queue=self.QUEUE)
        self.assertEqual(wish["event_class"], "merge_group")
        self.assertIn("yield=narrow", self.stderr)
        self.assertIn("slot_rank_carried|", self.log())

    def test_the_lane_still_boots_the_short_job(self) -> None:
        out = self.lane("claim 2 2; echo \"$(select_work)\"", queue=self.QUEUE)
        self.assertEqual(out.split()[-1], f"1|self-hosted,x,{SHORT}|0")

    def test_controls_leave_the_lane_ranked_by_what_it_selected(self) -> None:
        push = (job("push", 700, True),)
        merge = self.QUEUE[MERGE]
        cases = {
            "no merge group waiting": {"queue": {SHORT: push}},
            "a long job shares the class": {"queue": {
                SHORT: push + (job("push", 600),), MERGE: merge}},
            "a pull request's proof comes next": {
                "tiers": (SHORT, PR, MERGE),
                "queue": {SHORT: push, PR: (job("pull_request", 900),), MERGE: merge}},
            "the merge-group scan failed": {"queue": {SHORT: push, MERGE: None}},
            "no declared short jobs": {"queue": self.QUEUE, "short_jobs": ""},
        }
        for name, case in cases.items():
            with self.subTest(name):
                for path in self.root.glob("queue/*"):
                    path.unlink()
                wish = self.claim(**case)
                self.assertEqual(wish["event_class"], "other")
                self.assertIn("yield=wide", self.stderr)

    def test_a_pull_requests_short_job_does_not_hide_it_either(self) -> None:
        wish = self.claim(queue={SHORT: (job("pull_request", 700, True),),
                                 MERGE: self.QUEUE[MERGE]})
        self.assertEqual(wish["event_class"], "merge_group")

    def test_the_place_is_given_back_when_the_merge_group_job_goes(self) -> None:
        self.lane("claim 2 2; rm " + str(self.root / "queue" / MERGE) + "*; claim 2 2",
                  queue=self.QUEUE)
        self.assertEqual(self.wish()["event_class"], "other")

    def test_the_extra_scan_is_one_and_only_behind_a_short_job(self) -> None:
        self.lane("claim 2 2", queue=self.QUEUE)
        self.assertEqual(self.scans.read_text().split(), [SHORT, MERGE])
        (self.root / "queue" / SHORT).unlink()
        self.lane("claim 2 2", queue={MERGE: self.QUEUE[MERGE]})
        self.assertEqual(self.scans.read_text().split(), [SHORT, MERGE])
        self.lane("claim 2 2", queue=self.QUEUE, mode="off")
        self.assertEqual(self.scans.read_text().split(), [SHORT])

    def test_a_carried_place_never_passes_an_older_merge_group(self) -> None:
        # The short boost is not carried along: with short_job_first on it
        # would put a job of no merge group ahead of an older merge group's.
        self.env["TARTCI_SHORT_JOB_FIRST"] = "on"
        argv = [sys.executable, str(SLOT), "decide", "--store-dir", str(self.store),
                "--lane", "rival", "--free-slots", "0", "--cores", "1", "--priority", "110",
                "--pid", str(self.owner()), "--event-class", "merge_group",
                "--queued-at", ago(2600), "--mode", "on"]
        subprocess.run(argv, check=True, capture_output=True, env=self.env)
        self.assertIn("deferred=1", self.lane("claim 2 1", queue=self.QUEUE))


class DemandCommandTests(LoopTests):
    def test_what_one_scan_says(self) -> None:
        path = self.root / "d.json"
        cases = [((job("push", 9, True),), "other short"),
                 ((job("push", 9, True), job("push", 8)), "other long"),
                 ((job("merge_group", 9),), "merge_group long"),
                 ((), "unknown long")]
        for jobs, expected in cases:
            path.write_text(json.dumps(self.detail(jobs)))
            out = subprocess.run([sys.executable, str(SLOT), "demand", "--demand-file", str(path)],
                                 text=True, capture_output=True, check=True, env=self.env)
            self.assertEqual(out.stdout.strip(), expected)
        self.assertFalse(slot_priority.only_short(
            {**self.detail(cases[0][0]), "witness_only": True}))


if __name__ == "__main__":
    unittest.main()

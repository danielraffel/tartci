#!/usr/bin/env python3
"""The merge-queue head gets the next free slot, replayed from 2026-12-06 on m3.

Vellum's merge-queue head #1022 (run 47611119768, created 05:02:44Z) finished
its GPU job at 07:38Z, which queued its `sterile-consumer` job 146000653172.
Every group behind it (pr-1037 run 47611122283, pr-1028 run 47622744358) waited
on it. Two things kept it queued for over an hour:

* the scan read the NEWEST merge_group runs, so the head (third newest of
  three live groups) was outside the merge-group quota and only the rotation
  ever saw its job (4 of 13 m3 scans from 07:38Z);
* at 08:23:04Z m3's freed slot went to a forge pull_request job queued at
  06:50:05Z: past the 2700 s promotion bound it ranked as merge-group and won
  on age against the Vellum merge-group lane (queued_at 07:25:03Z, pr-1028's
  GPU job).

Review follow-ups covered here too: a merge_group run GitHub never retired
must not hold the scan's quota (age bound, and its last job read) or win slot
ties on its run age (the same bound in slot_demand and slot_priority), and a
lower-class job regains rank 0 after four promotion bounds so it cannot starve.

Each test here fails on the code before the fix (see the PR's revert checks).
Compatible with the hosts' Python 3.9.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List

import test_slot_priority as sp

import slot_demand
import slot_priority

WORKFLOW = "Locked macOS GPU proof"
BASE = ["self-hosted", "macOS", "ARM64"]
MG_LABEL = "vellum-build-macos-merge-group"
PR_LABEL = "vellum-build-macos"

HEAD_RUN = 47611119768  # pr-1022, the queue head
HEAD_RUN_CREATED = "2026-12-06T05:02:44Z"
HEAD_STERILE_JOB = 146000653172
HEAD_STERILE_CREATED = "2026-12-06T07:38:01Z"
PR1037_RUN = 47611122283
PR1028_RUN = 47622744358
PR1028_GPU_JOB = 145997314739
FORGE_RUN = 47619873250
FORGE_JOB = 145988313644
FORGE_JOB_CREATED = "2026-12-06T06:50:05Z"
REPLAY_AT = dt.datetime(2026, 12, 6, 8, 23, 4, tzinfo=dt.timezone.utc)


def _run(run_id: int, created: str, event: str, status: str = "queued") -> Dict[str, Any]:
    return {"id": run_id, "name": WORKFLOW, "event": event, "status": status,
            "created_at": created, "updated_at": created,
            "_page_key": f"{status}:1", "_page_sweep": 0}


def live_vellum_runs() -> List[Dict[str, Any]]:
    """The workflow's live runs at 08:23Z, ids and creation times as GitHub listed them."""
    return [
        _run(47624999052, "2026-12-06T07:52:35Z", "pull_request"),
        _run(PR1028_RUN, "2026-12-06T07:24:52Z", "merge_group"),
        _run(47618436893, "2026-12-06T06:32:37Z", "pull_request"),
        _run(47617637111, "2026-12-06T06:23:02Z", "pull_request"),
        _run(47612275537, "2026-12-06T05:16:34Z", "pull_request"),
        _run(PR1037_RUN, "2026-12-06T05:02:46Z", "merge_group"),
        _run(HEAD_RUN, HEAD_RUN_CREATED, "merge_group"),
        _run(47609218645, "2026-12-06T04:38:40Z", "pull_request"),
        _run(47608621284, "2026-12-06T04:31:19Z", "pull_request", "in_progress"),
        _run(47605671156, "2026-12-06T03:55:41Z", "pull_request"),
    ]


def m3_scanner(merge_group_quota: int = 2) -> Any:
    """m3's studio-vellum-gate scan settings (TARTCI_QUEUE_MERGE_GROUP_QUOTA=2, 5 fetches)."""
    import queue_scan

    value = object.__new__(queue_scan.QueueScanner)
    value.args = argparse.Namespace(newest_quota=2, max_job_fetches=5, page_offset_cap=64,
                                    merge_group_quota=merge_group_quota, negative_ttl=30,
                                    oldest_reserve_max_age=172800, priority_run=0)
    value.now = int(REPLAY_AT.timestamp())
    return value


class HeadScanTests(unittest.TestCase):
    def test_replay_the_head_is_read_on_every_refresh(self) -> None:
        # Twelve refreshes, state kept between them as live; the scan cadence
        # is minutes, so the oldest-run reservation re-arms every refresh at
        # worst. The head is in the merge-group priority set each time.
        scanner = m3_scanner()
        state: Dict[str, Any] = {}
        for refresh in range(12):
            with self.subTest(refresh=refresh):
                scanner.now = int(REPLAY_AT.timestamp()) + 200 * refresh
                selected, _ = scanner._candidate_runs(live_vellum_runs(), state)
                ids = [int(run["id"]) for run in selected]
                self.assertIn(HEAD_RUN, ids)
                self.assertLessEqual(len(ids), 5)

    def test_four_groups_the_oldest_with_a_queued_dependent_job_is_read(self) -> None:
        runs = live_vellum_runs() + [_run(47613000000, "2026-12-06T05:12:00Z", "merge_group")]
        selected, _ = m3_scanner()._candidate_runs(runs, {})
        ids = [int(run["id"]) for run in selected]
        self.assertIn(HEAD_RUN, ids)

    def test_merge_group_runs_are_taken_in_queue_order(self) -> None:
        # With the reservation already spent, the quota's two picks are the
        # two oldest groups, head first.
        state = {"oldest_reserved_at": {"47605671156": int(REPLAY_AT.timestamp())}}
        selected, _ = m3_scanner()._candidate_runs(live_vellum_runs(), state)
        self.assertEqual([int(run["id"]) for run in selected[:2]], [HEAD_RUN, PR1037_RUN])


STALE_RUN = 47500000001  # a merge_group run GitHub never retired


class StaleGroupScanTests(unittest.TestCase):
    """Oldest-first must not let a dead or ancient merge_group run hold the quota."""

    @staticmethod
    def _jobs(run: Dict[str, Any]) -> List[Dict[str, Any]]:
        if int(run["id"]) == STALE_RUN:
            return [{"id": 1, "status": "completed"}]
        if int(run["id"]) == HEAD_RUN:
            return [{"id": 145960843337, "status": "completed"},
                    {"id": HEAD_STERILE_JOB, "status": "queued"}]
        return [{"id": int(run["id"]) * 10, "status": "queued"}]

    def _refreshes(self, stale_created: str, count: int = 12) -> List[List[int]]:
        scanner = m3_scanner()
        runs = live_vellum_runs() + [_run(STALE_RUN, stale_created, "merge_group")]
        state: Dict[str, Any] = {}
        picks = []
        for refresh in range(count):
            scanner.now = int(REPLAY_AT.timestamp()) + 200 * refresh
            selected, _ = scanner._candidate_runs([dict(r) for r in runs], state)
            # What _discover does with each run whose jobs it read.
            for run in selected:
                scanner._note_merge_group_jobs(state, run, self._jobs(run))
            picks.append([int(run["id"]) for run in selected])
        return picks

    def test_a_30h_old_dead_group_stops_holding_the_quota_after_one_read(self) -> None:
        # 30 h is inside --oldest-reserve-max-age (48 h), so only its last job
        # read (no queued or running job) can move it aside. The first refresh
        # cannot know that yet; every refresh after it reads the head.
        picks = self._refreshes("2026-12-05T02:23:04Z")
        self.assertIn(STALE_RUN, picks[0])
        for refresh, ids in enumerate(picks[1:], start=1):
            with self.subTest(refresh=refresh):
                self.assertIn(HEAD_RUN, ids)

    def test_a_group_past_the_age_bound_never_takes_a_quota_slot(self) -> None:
        # Three days old: past --oldest-reserve-max-age, so it is left to the
        # rotation from the first refresh on.
        picks = self._refreshes("2026-12-03T08:23:04Z")
        for refresh, ids in enumerate(picks):
            with self.subTest(refresh=refresh):
                self.assertIn(HEAD_RUN, ids)

    def test_an_idle_group_that_comes_back_is_read_again(self) -> None:
        scanner = m3_scanner()
        state: Dict[str, Any] = {}
        head = _run(HEAD_RUN, HEAD_RUN_CREATED, "merge_group")
        scanner._note_merge_group_jobs(state, head, [{"status": "completed"}])
        self.assertIn(str(HEAD_RUN), state["merge_group_idle"])
        # With a spare quota slot the idle head is still read ...
        order = scanner._merge_group_order([head], [], state)
        self.assertEqual([int(r["id"]) for r in order], [HEAD_RUN])
        # ... and a read that shows its new job clears the record.
        scanner._note_merge_group_jobs(state, head, [{"status": "queued"}])
        self.assertNotIn(str(HEAD_RUN), state["merge_group_idle"])


class GapReadTests(unittest.TestCase):
    """A read between the head's GPU job completing and its sterile-consumer
    job being listed sees no live job (today's dependent-job shape). The head
    must not then wait for the rotation."""

    @staticmethod
    def _head_jobs(phase: str, now: int) -> List[Dict[str, Any]]:
        gpu = {"id": 145960843337, "status": "completed"}
        if phase == "running":
            return [{"id": 145960843337, "status": "in_progress"}]
        if phase == "gap":
            return [gpu]
        return [gpu, {"id": HEAD_STERILE_JOB, "status": "queued"}]

    def _picks(self, phases: List[str]) -> List[bool]:
        scanner = m3_scanner()
        runs = live_vellum_runs()
        state: Dict[str, Any] = {}
        hits = []
        for refresh, phase in enumerate(phases):
            scanner.now = int(REPLAY_AT.timestamp()) + 200 * refresh
            selected, _ = scanner._candidate_runs([dict(r) for r in runs], state)
            for run in selected:
                jobs = (self._head_jobs(phase, scanner.now) if int(run["id"]) == HEAD_RUN
                        else [{"id": int(run["id"]) * 10, "status": "queued"}])
                scanner._note_merge_group_jobs(state, run, jobs)
            hits.append(HEAD_RUN in [int(run["id"]) for run in selected])
        return hits

    def test_a_gap_read_hides_the_head_for_minutes_not_a_rotation(self) -> None:
        # GPU job running for three refreshes, the gap read at refresh 3, the
        # sterile-consumer job queued from refresh 4 on (refreshes 200 s apart).
        phases = ["running"] * 3 + ["gap"] + ["queued"] * 26
        hits = self._picks(phases)
        self.assertTrue(all(hits[:4]), hits)
        # Back in queue order once MERGE_GROUP_IDLE_RECHECK_SECS (300 s) pass.
        self.assertTrue(all(hits[5:]), "".join("H" if h else "." for h in hits))

    def test_a_job_that_just_completed_does_not_mark_the_group_idle(self) -> None:
        scanner = m3_scanner()
        state: Dict[str, Any] = {}
        head = _run(HEAD_RUN, HEAD_RUN_CREATED, "merge_group")
        just = slot_demand.iso(REPLAY_AT - dt.timedelta(seconds=30))
        scanner._note_merge_group_jobs(
            state, head, [{"status": "completed", "completed_at": just}])
        self.assertNotIn(str(HEAD_RUN), state.get("merge_group_idle", {}))
        # Past the grace the same read is idle.
        long_ago = slot_demand.iso(REPLAY_AT - dt.timedelta(minutes=30))
        scanner._note_merge_group_jobs(
            state, head, [{"status": "completed", "completed_at": long_ago}])
        self.assertIn(str(HEAD_RUN), state["merge_group_idle"])

    def test_a_run_idle_again_is_rechecked_after_the_live_groups(self) -> None:
        import queue_scan

        scanner = m3_scanner()
        now = int(REPLAY_AT.timestamp())
        scanner.now = now
        dead = _run(STALE_RUN, "2026-12-05T02:23:04Z", "merge_group")
        head = _run(HEAD_RUN, HEAD_RUN_CREATED, "merge_group")
        recheck = queue_scan.MERGE_GROUP_IDLE_RECHECK_SECS
        # Read idle once, long enough ago: back in queue order, ahead of the head.
        state = {"merge_group_idle": {str(STALE_RUN): {"at": now - recheck, "count": 1}}}
        order = [int(r["id"]) for r in scanner._merge_group_order([head, dead], [], state)]
        self.assertEqual(order, [STALE_RUN, HEAD_RUN])
        # Read idle three times and due again: re-read only after the head.
        state = {"merge_group_idle": {str(STALE_RUN): {"at": now - 4 * recheck, "count": 3}}}
        order = [int(r["id"]) for r in scanner._merge_group_order([head, dead], [], state)]
        self.assertEqual(order, [HEAD_RUN, STALE_RUN])
        # Each idle read in a row doubles the interval, up to the cap.
        scanner._note_merge_group_jobs(state, dead, [{"status": "completed"}])
        self.assertEqual(state["merge_group_idle"][str(STALE_RUN)]["count"], 4)


_SHIFT = dt.datetime.now(dt.timezone.utc) - REPLAY_AT


def t(stamp: str) -> str:
    """A replay timestamp moved so 08:23:04Z is now: the gaps stay exact,
    and the age bounds (which read the wall clock) see today's ages."""
    return slot_demand.iso(slot_demand.parse_ts(stamp) + _SHIFT)


def now_epoch() -> float:
    return (REPLAY_AT + _SHIFT).timestamp()


def detail_file(path: Path, rows: List[Dict[str, Any]]) -> str:
    detail = slot_demand.DemandDetail()
    for run, job in rows:
        detail.add(run, job)
    detail.write(str(path))
    return str(path)


def head_detail(path: Path, head_visible: bool = True) -> str:
    """m3 studio-vellum-gate's merge-group scan: pr-1028's GPU job, and the head's sterile job."""
    rows = [(_run(PR1028_RUN, t("2026-12-06T07:24:52Z"), "merge_group"),
             {"id": PR1028_GPU_JOB, "created_at": t("2026-12-06T07:25:03Z"),
              "labels": [*BASE, MG_LABEL]})]
    if head_visible:
        rows.append((_run(HEAD_RUN, t(HEAD_RUN_CREATED), "merge_group"),
                     {"id": HEAD_STERILE_JOB, "created_at": t(HEAD_STERILE_CREATED),
                      "name": "sterile-consumer", "labels": [*BASE, MG_LABEL]}))
    return detail_file(path, rows)


def forge_detail(path: Path) -> str:
    return detail_file(path, [(
        {"id": FORGE_RUN, "event": "pull_request", "created_at": t("2026-12-06T06:50:00Z")},
        {"id": FORGE_JOB, "created_at": t(FORGE_JOB_CREATED), "labels": ["forge-gate-fast"]},
    )])


class SlotBase(sp.Base):
    def decide_from(self, lane: str, demand: str, *, repo: str, free: int = 1,
                    priority: str = "100") -> Dict[str, Any]:
        argv = [sys.executable, str(sp.SLOT), "decide", "--store-dir", str(self.store),
                "--lane", lane, "--repo", repo, "--free-slots", str(free),
                "--cores", "4", "--priority", priority, "--pid", str(self.owner()),
                "--demand-file", demand, "--promote-after-secs", "2700",
                "--capacity", "24", "--reserved-gate-cores", "12",
                "--capacity-mem-mb", "0", "--json", "--mode", "on"]
        proc = subprocess.run(argv, text=True, capture_output=True, check=False, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)


class HeadSlotTests(SlotBase):
    def test_replay_0823_the_freed_slot_goes_to_the_merge_queue(self) -> None:
        # The forge lane was waiting when the slot freed; its job had waited
        # 93 min, past the promotion bound. Both scan outcomes of the Vellum
        # lane (head visible or not) must win the slot.
        for visible in (True, False):
            with self.subTest(head_visible=visible):
                self.store_reset()
                forge = forge_detail(self.root / "forge.json")
                vellum = head_detail(self.root / "vellum.json", visible)
                self.decide_from("studio-forge-gate-01", forge, repo="Generous-Corp/forge",
                                 free=0)
                mg = self.decide_from("studio-vellum-gate-01", vellum,
                                      repo="Generous-Corp/vellum", priority="vm")
                self.assertEqual(mg["self"]["event_class"], "merge_group")
                self.assertEqual(mg["decision"], "claim", mg)
                pr = self.decide_from("studio-forge-gate-01", forge, repo="Generous-Corp/forge")
                self.assertEqual(pr["decision"], "defer")
                self.assertEqual(pr["winner"]["lane"], "studio-vellum-gate-01")
                self.assertEqual(pr["self"]["effective_rank"], slot_priority.PROMOTED_RANK)

    def test_an_older_merge_group_beats_a_newer_one(self) -> None:
        # Another repository's merge-group lane holds a group created at 07:00Z
        # whose job is older (07:00:10Z) than the head's sterile job (07:38Z).
        # The head's group was created at 05:02:44Z, so it ranks first.
        other = detail_file(self.root / "pulp.json", [(
            {"id": 1, "event": "merge_group", "created_at": t("2026-12-06T07:00:00Z")},
            {"id": 11, "created_at": t("2026-12-06T07:00:10Z"), "labels": ["pulp-build-merge-group"]},
        )])
        head_only = detail_file(self.root / "head.json", [(
            _run(HEAD_RUN, t(HEAD_RUN_CREATED), "merge_group"),
            {"id": HEAD_STERILE_JOB, "created_at": t(HEAD_STERILE_CREATED),
             "labels": [*BASE, MG_LABEL]},
        )])
        self.decide_from("pulp-gate", other, repo="Generous-Corp/pulp", free=0)
        head = self.decide_from("studio-vellum-gate-01", head_only, repo="Generous-Corp/vellum",
                                priority="vm")
        self.assertEqual(head["self"]["queued_at"], t(HEAD_RUN_CREATED))
        self.assertEqual(head["decision"], "claim", head)
        pulp = self.decide_from("pulp-gate", other, repo="Generous-Corp/pulp")
        self.assertEqual(pulp["decision"], "defer")
        self.assertEqual(pulp["winner"]["lane"], "studio-vellum-gate-01")

    def test_control_with_no_merge_group_demand_the_promoted_pr_still_wins(self) -> None:
        forge = forge_detail(self.root / "forge.json")
        young = detail_file(self.root / "young.json", [(
            {"id": 47625997913, "event": "pull_request", "created_at": t("2026-12-06T08:04:41Z")},
            {"id": 146007511493, "created_at": slot_demand.iso(
                dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=600)),
             "labels": [*BASE, PR_LABEL]},
        )])
        self.decide_from("studio-forge-gate-01", forge, repo="Generous-Corp/forge", free=0)
        vellum_pr = self.decide_from("studio-vellum-gate-pr-01", young,
                                     repo="Generous-Corp/vellum")
        self.assertEqual(vellum_pr["decision"], "defer")
        self.assertEqual(vellum_pr["winner"]["lane"], "studio-forge-gate-01")

    def store_reset(self) -> None:
        path = slot_priority.intents_file(self.store)
        if path.exists():
            path.unlink()


class StarvationBoundTests(sp.Base):
    def rank(self, lane: str, event_class: str, labels: str, queued_ago: int) -> Any:
        out = self.decide(lane, event_class=event_class, queued_ago=queued_ago, free=0,
                          priority="120",
                          extra=("--labels", labels, "--release-first", "1",
                                 "--promote-after-secs", "2700"))
        return out["self"]["effective_rank"]

    def test_lower_classes_regain_rank_zero_after_four_promotion_bounds(self) -> None:
        pr_gate = "self-hosted,macOS,ARM64,pulp-build,pulp-build-vm,pulp-release-pr-gate"
        cases = [("pulp-release-pr-gate", "pull_request", pr_gate),
                 ("untagged-release", "release", "self-hosted,macOS,ARM64,pulp-build"),
                 ("push", "other", "self-hosted,x")]
        for lane, cls, labels in cases:
            with self.subTest(lane=lane):
                self.assertEqual(self.rank(lane, cls, labels, 3 * 2700),
                                 slot_priority.PROMOTED_RANK)
                self.assertEqual(self.rank(lane, cls, labels, 4 * 2700 + 60), 0)

    def test_a_starved_pr_beats_a_younger_merge_group_on_age(self) -> None:
        self.decide("starved-pr", event_class="pull_request", queued_ago=4 * 2700 + 60,
                    free=0, extra=("--promote-after-secs", "2700"))
        mg = self.decide("mg", event_class="merge_group", queued_ago=600,
                         extra=("--promote-after-secs", "2700"))
        self.assertEqual(mg["decision"], "defer")
        self.assertEqual(mg["winner"]["lane"], "starved-pr")

    def test_a_tagged_release_keeps_its_rank_however_long_it_waits(self) -> None:
        tagged = sp.RELEASE_LABELS
        self.assertEqual(self.rank("pulp-release-slot", "other", tagged, 10 * 2700), -1)


class StaleGroupSlotTests(SlotBase):
    """A never-retired group (the 47611119768 shape: an old run with a fresh
    queued job) must not win cross-repo ties on its run age."""

    def _stale(self, **detail_args: Any) -> Dict[str, Any]:
        detail = slot_demand.DemandDetail(**detail_args)
        detail.add(_run(HEAD_RUN, slot_demand.iso(
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)), "merge_group"),
            {"id": HEAD_STERILE_JOB, "created_at": t(HEAD_STERILE_CREATED)})
        return detail.as_dict()

    def test_the_stale_group_ranks_by_its_job_and_loses_to_a_live_group(self) -> None:
        stale = self.root / "stale.json"
        stale.write_text(json.dumps(self._stale()))
        live = detail_file(self.root / "live.json", [(
            {"id": 1, "event": "merge_group", "created_at": t("2026-12-06T07:00:00Z")},
            {"id": 11, "created_at": t("2026-12-06T07:00:10Z"), "labels": ["pulp-build-merge-group"]},
        )])
        self.decide_from("stale-lane", str(stale), repo="Generous-Corp/vellum", free=0)
        pulp = self.decide_from("pulp-gate", live, repo="Generous-Corp/pulp")
        self.assertEqual(pulp["decision"], "claim", pulp)

    def test_the_writer_drops_the_stale_group_age(self) -> None:
        row = self._stale()["classes"]["merge_group"]
        self.assertNotIn("oldest_run_created_at", row)

    def test_the_ranker_ignores_a_stale_group_age_from_an_unbounded_writer(self) -> None:
        detail = self._stale(group_age_max_secs=0)
        self.assertIn("oldest_run_created_at", detail["classes"]["merge_group"])
        del detail["group_age_max_secs"]  # a detail from a writer without the field
        cls, queued = slot_priority.demand_from_detail(detail, 2700, now_epoch())
        self.assertEqual((cls, queued), ("merge_group", t(HEAD_STERILE_CREATED)))

    def test_the_ranker_uses_the_scanners_configured_bound(self) -> None:
        # 3-day-old group: past the 48 h default, inside a 7-day configured bound.
        wide = self._stale(group_age_max_secs=7 * 86400)
        self.assertEqual(wide["group_age_max_secs"], 7 * 86400)
        cls, queued = slot_priority.demand_from_detail(wide, 2700, now_epoch())
        self.assertEqual(cls, "merge_group")
        self.assertEqual(queued, wide["classes"]["merge_group"]["oldest_run_created_at"])
        # 0 = unbounded, persisted by the writer and honoured by the ranker.
        unbounded = self._stale(group_age_max_secs=0)
        self.assertEqual(unbounded["group_age_max_secs"], 0)
        cls, queued = slot_priority.demand_from_detail(unbounded, 2700, now_epoch())
        self.assertEqual(queued, unbounded["classes"]["merge_group"]["oldest_run_created_at"])
        # A tighter configured bound than the age drops it in the ranker too.
        tight = self._stale(group_age_max_secs=7 * 86400)
        tight["group_age_max_secs"] = 3600
        cls, queued = slot_priority.demand_from_detail(tight, 2700, now_epoch())
        self.assertEqual(queued, t(HEAD_STERILE_CREATED))


class GroupAgeDetailTests(unittest.TestCase):
    def test_merge_group_queued_at_is_the_oldest_group_not_its_late_job(self) -> None:
        detail = slot_demand.DemandDetail()
        detail.add(_run(PR1028_RUN, t("2026-12-06T07:24:52Z"), "merge_group"),
                   {"created_at": t("2026-12-06T07:25:03Z")})
        detail.add(_run(HEAD_RUN, t(HEAD_RUN_CREATED), "merge_group"),
                   {"created_at": t(HEAD_STERILE_CREATED)})
        cls, queued = slot_priority.demand_from_detail(detail.as_dict(), 2700,
                                                       now_epoch())
        self.assertEqual((cls, queued), ("merge_group", t(HEAD_RUN_CREATED)))

    def test_a_lane_seeing_an_older_pr_job_still_ranks_as_that_pr(self) -> None:
        # Group age only reorders merge-group lanes: a lane whose labels match
        # an older PR job keeps that job's class and age, as before.
        detail = slot_demand.DemandDetail()
        detail.add({"event": "pull_request", "created_at": t("2026-12-06T04:00:00Z")},
                   {"created_at": t("2026-12-06T04:00:05Z")})
        detail.add(_run(HEAD_RUN, t(HEAD_RUN_CREATED), "merge_group"),
                   {"created_at": t(HEAD_STERILE_CREATED)})
        cls, queued = slot_priority.demand_from_detail(detail.as_dict(), 2700,
                                                       now_epoch())
        self.assertEqual((cls, queued), ("pull_request", t("2026-12-06T04:00:05Z")))


if __name__ == "__main__":
    unittest.main()

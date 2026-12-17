#!/usr/bin/env python3
"""A queued job the scan has seen stays demand until its run changes.

Replays a Vellum merge queue from 2026-12-17. Merge-group run 49947898243's
GPU job queued at 01:08:45Z and was counted while the run was one of the two
newest. Once two newer pull_request runs arrived (01:26Z, 01:27Z) it dropped
out of every scan: the merge-group quota went to three older groups (one whose
GPU job was already running, two whose sterile-consumer jobs were queued), the
newest quota went to newer PR runs, and the one rotating slot reached it about
once an hour. When the older head's job started at 02:14Z the merge-group tier
read zero demand while the job was still queued, so no lane minted a runner
for it.

The fix carries a run's last job read forward while GitHub lists the run with
the same `updated_at` and status. A queued job starting, finishing or being
cancelled moves the run's `updated_at`, so an unchanged run still holds that
job. Carried runs cost no API call and take no fetch slot.

Run ids and job ids are the incident's; times are relative to now because the
scan judges age against the wall clock. Compatible with the hosts' Python 3.9.
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import test_paginated_queue_scan as helpers

WORKFLOW = "Locked macOS GPU proof"
BASE = ["self-hosted", "macOS", "ARM64"]
MERGE_CLASS = "self-hosted,macOS,ARM64,vellum-host-a,vellum-build-macos-merge-group"
STERILE_CLASS = "self-hosted,macOS,ARM64,vellum-host-a,vellum-sterile-consumer"

HEAD_RUN = 49936002996          # oldest group, GPU job running on a runner
SERVED_A = 49946003872          # GPU done, sterile-consumer queued
SERVED_B = 49946572586          # GPU done, sterile-consumer queued
TARGET_RUN = 49947898243        # GPU job queued, the stranded one
TARGET_JOB = 153952231219
NEWER_RUN = 49955957427         # newer group, GPU job running
OLD_PR_RUN = 49752529042        # 18 h old PR run (inside the 48 h bound)


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


class Queue:
    """The workflow's listed runs and their jobs, as GitHub would answer."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.runs: Dict[int, Dict[str, Any]] = {}
        self.jobs: Dict[int, List[Dict[str, Any]]] = {}
        self.job_reads: Dict[int, int] = {}

    def add(self, run_id: int, minutes_ago: float, event: str, status: str,
            jobs: List[Dict[str, Any]]) -> None:
        created = _stamp(self.now - timedelta(minutes=minutes_ago))
        self.runs[run_id] = {"id": run_id, "name": WORKFLOW, "event": event,
                             "status": status, "created_at": created,
                             "updated_at": created}
        for job in jobs:
            job["created_at"] = job["created_at"] or created
        self.jobs[run_id] = jobs

    def touch(self, run_id: int, status: str) -> None:
        self.runs[run_id]["status"] = status
        self.runs[run_id]["updated_at"] = _stamp(datetime.now(timezone.utc))

    def api(self, path: str) -> Dict[str, Any]:
        if path == "rate_limit":
            return helpers.AUTHENTICATED_RATE_LIMIT
        if path.endswith("/actions/workflows?per_page=100"):
            return {"workflows": [{"id": 99, "name": WORKFLOW}]}
        for status in ("pending", "queued", "in_progress"):
            if f"status={status}&" in path:
                if "page=1" not in path.split("&"):
                    return {"workflow_runs": []}
                listed = [dict(r) for r in self.runs.values() if r["status"] == status]
                listed.sort(key=lambda r: r["created_at"], reverse=True)
                return {"workflow_runs": listed}
        for run_id, run_jobs in self.jobs.items():
            if f"/actions/runs/{run_id}/jobs?" in path:
                self.job_reads[run_id] = self.job_reads.get(run_id, 0) + 1
                return {"jobs": [dict(job) for job in run_jobs]}
        raise AssertionError(f"unexpected API path: {path}")


def _job(job_id: int, status: str, label: str, runner: str = "") -> Dict[str, Any]:
    job = {"id": job_id, "status": status, "labels": [*BASE, label],
           "created_at": None, "runner_name": runner}
    return job


def incident_queue(now: datetime, with_newer_prs: bool) -> Queue:
    q = Queue(now)
    mg = "vellum-build-macos-merge-group"
    pr = "vellum-build-macos"
    sterile = "vellum-sterile-consumer"
    q.add(HEAD_RUN, 170, "merge_group", "in_progress",
          [_job(153911617170, "in_progress", mg, runner="slot-runner-1")])
    q.add(SERVED_A, 107, "merge_group", "queued",
          [_job(153945856167, "completed", mg), _job(153975092070, "queued", sterile)])
    q.add(SERVED_B, 103, "merge_group", "queued",
          [_job(153947806604, "completed", mg), _job(153982512897, "queued", sterile)])
    q.add(TARGET_RUN, 95, "merge_group", "queued", [_job(TARGET_JOB, "queued", mg)])
    q.add(OLD_PR_RUN, 18 * 60, "pull_request", "in_progress",
          [_job(153975768221, "queued", pr)])
    # Older PR backlog: the queued half the rotation has to walk.
    for i in range(10):
        q.add(49800000000 + i, 600 - 40 * i, "pull_request", "queued",
              [_job(153800000000 + i, "queued", pr)])
    for i in range(6):
        q.add(49900000000 + i, 400 - 50 * i, "pull_request", "in_progress",
              [_job(153900000000 + i, "in_progress", pr, runner=f"runner-{i}")])
    if with_newer_prs:
        q.add(NEWER_RUN, 40, "merge_group", "in_progress",
              [_job(153979157890, "in_progress", mg, runner="slot-runner-2")])
        for i in range(6):
            q.add(49950000000 + i, 80 - 12 * i, "pull_request", "queued",
                  [_job(153960000000 + i, "queued", pr)])
    return q


class CarriedDemandTests(unittest.TestCase):
    def _scanner(self, directory: str, q: Queue, labels: str, **overrides: Any) -> Any:
        # Every discovery is a fresh fetch (the 160 s snapshot cadence), with
        # the merge-group quota and fetch cap the Vellum lanes render.
        return helpers.PaginatedQueueScanTests()._scanner(
            "tart-macos-tier", Path(directory) / "state.json", q.api,
            force_refresh=True, workflow=WORKFLOW, labels=labels,
            negative_ttl=30, merge_group_quota=2, oldest_reserve_max_age=172800,
            **overrides)

    def _replay(self, refreshes: int, **overrides: Any) -> List[int]:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            # While the target is one of the two newest runs it is read.
            first = incident_queue(now, with_newer_prs=False)
            self.assertEqual(
                self._scanner(directory, first, MERGE_CLASS, **overrides).scan(), 1)
            self.assertIn(TARGET_RUN, first.job_reads)
            # Newer PR runs and a newer group arrive; the head's job is running.
            q = incident_queue(now, with_newer_prs=True)
            return [self._scanner(directory, q, MERGE_CLASS, **overrides).scan()
                    for _ in range(refreshes)]

    def test_replay_the_stranded_group_stays_demand_on_every_refresh(self) -> None:
        counts = self._replay(refreshes=24)
        self.assertEqual(counts, [1] * 24, counts)

    def test_control_without_the_carry_the_tier_reads_zero(self) -> None:
        # The shape before the fix: the queued job is read on at most a few
        # of the refreshes, and the tier reports no demand on the rest.
        counts = self._replay(refreshes=24, carry_queued_reads=0)
        self.assertGreaterEqual(counts.count(0), 20, counts)

    def test_carried_runs_add_no_job_reads(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            self._scanner(directory, incident_queue(now, False), MERGE_CLASS).scan()
            q = incident_queue(now, with_newer_prs=True)
            for _ in range(10):
                self._scanner(directory, q, MERGE_CLASS).scan()
            # The fetch cap (5 per discovery) is unchanged.
            self.assertLessEqual(sum(q.job_reads.values()), 5 * 10)
            # And the carried target is not re-read while unchanged.
            self.assertNotIn(TARGET_RUN, q.job_reads)

    def test_a_changed_run_is_not_carried(self) -> None:
        # The target's job starts: GitHub moves the run's updated_at, the
        # carried read no longer applies, and the tier reads no demand from it.
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            self._scanner(directory, incident_queue(now, False), MERGE_CLASS).scan()
            q = incident_queue(now, with_newer_prs=True)
            self.assertEqual(self._scanner(directory, q, MERGE_CLASS).scan(), 1)
            q.jobs[TARGET_RUN] = [_job(TARGET_JOB, "in_progress",
                                       "vellum-build-macos-merge-group", runner="r")]
            q.touch(TARGET_RUN, "in_progress")
            counts = [self._scanner(directory, q, MERGE_CLASS).scan() for _ in range(6)]
            self.assertEqual(counts, [0] * 6, counts)

    def test_a_run_that_left_the_listing_is_not_carried(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            self._scanner(directory, incident_queue(now, False), MERGE_CLASS).scan()
            q = incident_queue(now, with_newer_prs=True)
            del q.runs[TARGET_RUN]
            counts = [self._scanner(directory, q, MERGE_CLASS).scan() for _ in range(4)]
            self.assertEqual(counts, [0] * 4, counts)

    def test_a_run_past_the_age_bound_is_not_carried(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            first = incident_queue(now, False)
            self.assertEqual(self._scanner(directory, first, MERGE_CLASS).scan(), 1)
            q = incident_queue(now, with_newer_prs=True)
            # Same updated_at as the carried read, but created three days ago.
            stamp = _stamp(now - timedelta(days=3))
            for queue in (q,):
                queue.runs[TARGET_RUN]["created_at"] = stamp
            scanner = self._scanner(directory, q, MERGE_CLASS)
            discovered = scanner._discover()
            self.assertNotIn(TARGET_RUN, [int(r["id"]) for r in discovered
                                          if r.get("_carried")])

    def test_other_tiers_read_the_carried_snapshot_by_their_own_labels(self) -> None:
        # The sterile-consumer tier shares the discovery; carrying the target
        # (a merge-group job) never shows up as sterile-consumer demand.
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            self._scanner(directory, incident_queue(now, False), MERGE_CLASS).scan()
            q = incident_queue(now, with_newer_prs=True)
            q.jobs[SERVED_A] = [_job(153945856167, "completed", "vellum-build-macos-merge-group")]
            q.jobs[SERVED_B] = [_job(153947806604, "completed", "vellum-build-macos-merge-group")]
            q.touch(SERVED_A, "completed")
            q.touch(SERVED_B, "completed")
            del q.runs[SERVED_A]
            del q.runs[SERVED_B]
            self.assertEqual(self._scanner(directory, q, STERILE_CLASS).scan(), 0)


PR1197_RUN = 49874660410        # PR run whose GPU proof ran on another host
PR1197_STERILE_JOB = 153951381592


class SterileConsumerTests(unittest.TestCase):
    """The same drop for a non-GPU class: vellum#1197's sterile-consumer job.

    Its GPU proof ended at 01:07:05Z on another host, which queued the
    sterile-consumer job. The run was created hours earlier, so on this host it
    is never newest and is no merge group: only the rotation reads it, and the
    sterile-consumer tier read zero between those reads while it stayed queued.
    """

    def _queue(self, now: datetime) -> Queue:
        q = incident_queue(now, with_newer_prs=True)
        q.add(PR1197_RUN, 6 * 60 + 15, "pull_request", "queued",
              [_job(153694026697, "completed", "vellum-build-macos"),
               _job(PR1197_STERILE_JOB, "queued", "vellum-sterile-consumer")])
        # The two merge groups' sterile jobs have been served; only #1197's waits.
        for run_id, gpu in ((SERVED_A, 153945856167), (SERVED_B, 153947806604)):
            q.jobs[run_id] = [_job(gpu, "completed", "vellum-build-macos-merge-group")]
        return q

    def _counts(self, refreshes: int, **overrides: Any) -> List[int]:
        now = datetime.now(timezone.utc)
        q = self._queue(now)
        with tempfile.TemporaryDirectory() as directory:
            return [CarriedDemandTests()._scanner(
                directory, q, STERILE_CLASS, **overrides).scan()
                for _ in range(refreshes)]

    def test_once_read_the_sterile_job_is_demand_on_every_later_refresh(self) -> None:
        counts = self._counts(refreshes=80)
        self.assertIn(1, counts, counts)
        first = counts.index(1)
        self.assertEqual(counts[first:], [1] * (80 - first), counts)

    def test_control_without_the_carry_it_drops_after_its_read(self) -> None:
        counts = self._counts(refreshes=80, carry_queued_reads=0)
        self.assertIn(1, counts, counts)
        first = counts.index(1)
        self.assertIn(0, counts[first:], counts)


def setUpModule() -> None:
    helpers.setUpModule()


def tearDownModule() -> None:
    helpers.tearDownModule()


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Bounded, paginated, fair GitHub Actions queue scanner for VM providers."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import subprocess
import tempfile
import time
import zlib
from math import ceil
from pathlib import Path
from typing import Any

from bounded_subprocess import run_bounded
from slot_demand import DemandDetail, job_labels, parse_short_jobs
import queue_head_inversion
from observation_lock import FairObservationLock, ObservationBackoff, ObservationTimeout, timed_out
from gh_identity import (
    NO_VALID_CREDENTIALS,
    AuthPreflightError,
    GitHubIdentity,
    classify_failure,
    forget_identity,
    remember_unproven,
    resolve_identity,
)

RUNS_PER_PAGE = 100


class GitHubApiError(RuntimeError):
    def __init__(
        self,
        path: str,
        returncode: int,
        stderr: str,
        identity: "GitHubIdentity | None" = None,
    ) -> None:
        # The message leads with a reason code so the cause survives every
        # hop to the operator log. A scan that reports only that it failed
        # reads there exactly like a queue with nothing in it.
        self.reason = classify_failure(
            f"GitHub API failed for {path}: {stderr.strip()}", identity
        )
        super().__init__(str(self.reason))
        self.status = 404 if "HTTP 404" in stderr or "404 Not Found" in stderr else None
        self.returncode = returncode


# Discovery-state key: merge_group run id -> {"at": when its last job read
# showed no queued or running job, "count": such reads in a row}
# (queue_scan.QueueScanner._merge_group_order).
MERGE_GROUP_IDLE_KEY = "merge_group_idle"
# A run read idle once goes back in queue order after this long: a read that
# lands between a group's first job completing and its dependent job being
# listed sees no live job, and the head must not wait for the rotation. A run
# read idle again is re-read only when a quota slot is spare, at most every
# RECHECK * 2**(count-1) seconds, capped, so a run GitHub never retired stops
# costing the live head its slot.
MERGE_GROUP_IDLE_RECHECK_SECS = 300
MERGE_GROUP_IDLE_RECHECK_CAP_SECS = 3600
# A run whose last job completed this recently is not idle: its dependent job
# may not be listed yet.
MERGE_GROUP_IDLE_GRACE_SECS = 600


def _idle_record(value: Any) -> tuple[int, int] | None:
    """(at, count) of a merge_group idle record; a bare time is one read."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value, 1
    if isinstance(value, dict) and isinstance(value.get("at"), int):
        count = value.get("count")
        return value["at"], count if isinstance(count, int) and count > 0 else 1
    return None


def _created_key(run: dict[str, Any]) -> str:
    return str(run.get("created_at") or "")


def _fresh(timestamp: str, max_age_seconds: int) -> bool:
    if max_age_seconds <= 0:
        return True
    try:
        created = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return False
    return (dt.datetime.now(dt.timezone.utc) - created).total_seconds() <= max_age_seconds


def _age_seconds(timestamp: str, now: int) -> float:
    """Seconds since an ISO-8601 timestamp; 0 when it cannot be read, so an
    unreadable date never demotes a run."""
    try:
        created = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return 0.0
    return now - created.timestamp()


def _old_enough(timestamp: str, min_age_seconds: int, now: int) -> bool:
    if min_age_seconds <= 0:
        return True
    try:
        created = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return False
    return now - int(created.timestamp()) >= min_age_seconds


class QueueScanner:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        configured_workflows = (
            [args.workflow] if isinstance(args.workflow, str) else args.workflow
        )
        self.workflows = tuple(
            dict.fromkeys(
                workflow
                for workflow in configured_workflows
                if isinstance(workflow, str) and workflow
            )
        )
        if not self.workflows:
            raise ValueError("at least one workflow name is required")
        self.workflow_set = set(self.workflows)
        self.labels = {label.strip().lower() for label in args.labels.split(",") if label.strip()}
        self.job_statuses = {
            status.strip().lower()
            for status in args.job_statuses.split(",")
            if status.strip()
        }
        if args.newest_quota >= args.max_job_fetches:
            raise ValueError("newest_quota must be less than max_job_fetches")
        namespace = "\0".join(
            (
                args.repo.lower(),
                "\0".join(sorted(self.workflows)),
                ",".join(sorted(self.labels)),
                args.provider,
                args.lane_id,
                ",".join(sorted(self.job_statuses)),
            )
        )
        digest = hashlib.sha256(namespace.encode("utf-8")).hexdigest()[:16]
        base_state_path = Path(args.state_file)
        suffix = base_state_path.suffix or ".json"
        self.state_path = base_state_path.with_name(
            f"{base_state_path.stem}.{digest}{suffix}"
        )
        self.lock_path = self.state_path.with_suffix(f"{self.state_path.suffix}.lock")
        discovery_namespace = "\0".join(
            (args.repo.lower(), *sorted(self.workflows))
        )
        discovery_digest = hashlib.sha256(
            discovery_namespace.encode("utf-8")
        ).hexdigest()[:16]
        base_discovery_path = Path(args.shared_cache_file)
        discovery_suffix = base_discovery_path.suffix or ".json"
        self.discovery_path = base_discovery_path.with_name(
            f"{base_discovery_path.stem}.{discovery_digest}{discovery_suffix}"
        )
        self.discovery_lock_path = self.discovery_path.with_suffix(
            f"{self.discovery_path.suffix}.lock"
        )
        self.discovery_fetch_path = self.discovery_path.with_suffix(
            f"{self.discovery_path.suffix}.fetching"
        )
        self.observation_lock_path = Path(args.observation_lock_file)
        self.lock_deadline = time.monotonic() + args.observation_lock_timeout
        self.state: dict[str, Any] = {}
        self.now = int(time.time())
        # Resolved once, tolerantly: callers that build a Namespace directly
        # (the test suites, and any in-process consumer) predate this option
        # and must keep the historical behaviour rather than raising.
        self.exclude_assigned = bool(getattr(args, "exclude_assigned", 0))
        self.api_calls = 0
        self.observation_lock_fd: int | None = None
        # Measured by the preflight and carried into every failure, so a
        # refusal names which credential hit which ceiling.
        self.identity: GitHubIdentity | None = None

    def _preflight_identity(self) -> None:
        """Refuse to read the queue behind a credential GitHub does not accept.

        An unauthenticated gh does not fail: it falls back to anonymous
        requests, which GitHub meters at 60/hour per IP for every host behind
        one address. The scan that follows then fails closed for a reason
        nothing records. The ceiling is read from `rate_limit`, which costs no
        quota and answers even when the allowance is spent.

        A ceiling that proves anonymity stops the scan. A probe the CLI will
        not answer does not: `ghapp` refuses an endpoint carrying no repository
        (the fleet's lanes run from a directory that is not a checkout), and
        blinding every lane over that would be the outage this exists to
        prevent. The identity is then carried as unproven, and an anonymous
        403 is still named from GitHub's own wording.
        """
        try:
            self.identity = resolve_identity(
                lambda: self._gh("rate_limit"), gh_cli=self.args.gh_cli
            )
            return
        except AuthPreflightError as error:
            if error.reason_code == NO_VALID_CREDENTIALS:
                raise
            detail = str(error)
        except (OSError, RuntimeError, ValueError) as error:
            reason = classify_failure(str(error), None)
            if reason.reason_code == NO_VALID_CREDENTIALS:
                raise
            detail = str(reason)
        self.identity = remember_unproven(self.args.gh_cli)
        print(
            f"queue scan identity unproven, reading the queue anyway: {detail}",
            file=os.sys.stderr,
        )

    def _gh(self, path: str) -> dict[str, Any]:
        if self.api_calls >= self.args.max_api_calls:
            raise RuntimeError(
                f"GitHub API call budget exhausted ({self.args.max_api_calls})"
            )
        self.api_calls += 1
        started = time.monotonic()
        result = run_bounded(
            [self.args.gh_cli, "api", path],
            timeout=min(self.args.gh_timeout, max(0.1, self.args.observation_lock_timeout / 2)),
            operation="queue_scan_github_api",
        )
        print(
            f"queue-scan-api path={path} elapsed_s={time.monotonic() - started:.3f}",
            file=os.sys.stderr,
        )
        if getattr(result, "timed_out", False):
            raise ObservationTimeout(
                f"queue_scan_github_api:timeout:timed out after {self.args.gh_timeout}s"
            )
        if result.returncode:
            error = GitHubApiError(path, result.returncode, result.stderr, self.identity)
            if error.reason.reason_code == NO_VALID_CREDENTIALS:
                forget_identity()
            raise error
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError(f"GitHub API returned non-object for {path}")
        return payload

    def record_timeout(self, error: BaseException) -> None:
        """Record timeout backoff without reacquiring the host observation flock."""
        if timed_out(error):
            FairObservationLock(
                str(self.observation_lock_path), self.args.observation_lock_timeout,
                self.args.repo, getattr(self.args, "observation_backoff_file", None),
                getattr(self.args, "observation_backoff_seconds", 30.0),
                getattr(self.args, "lane_id", None), getattr(self.args, "generation", None),
            ).mark_timeout()

    @staticmethod
    def _load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return dict(default)
        return payload if isinstance(payload, dict) else dict(default)

    @staticmethod
    def _save_json(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
            temporary = Path(handle.name)
        os.replace(temporary, path)

    def _load_state(self) -> dict[str, Any]:
        return self._load_json(
            self.state_path,
            {"cursor_run_id": None, "negative": {}},
        )

    def _save_state(self, cursor_run_id: int | None, negative: dict[str, Any]) -> None:
        self._save_json(
            self.state_path,
            {
                **self.state,
                "cursor_run_id": cursor_run_id,
                "negative": negative,
            },
        )

    @contextlib.contextmanager
    def _bounded_lock(self, path: Path, kind: str) -> Any:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+", encoding="utf-8") as handle:
            while True:
                try:
                    fcntl.flock(
                        handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                    )
                    break
                except BlockingIOError:
                    if time.monotonic() >= self.lock_deadline:
                        raise RuntimeError(
                            f"{kind} lock timed out after "
                            f"{self.args.observation_lock_timeout}s"
                        )
                    time.sleep(0.05)
            try:
                yield handle
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @contextlib.contextmanager
    def _state_lock(self) -> Any:
        with self._bounded_lock(self.lock_path, "queue state"):
            self.state = self._load_state()
            yield

    @contextlib.contextmanager
    def _discovery_lock(self) -> Any:
        with self._bounded_lock(self.discovery_lock_path, "queue discovery"):
            yield

    @contextlib.contextmanager
    def _observation_lock(self) -> Any:
        """Bound concurrent GitHub observation across every lane on this host."""
        try:
            with FairObservationLock(
                str(self.observation_lock_path), self.args.observation_lock_timeout,
                self.args.repo, getattr(self.args, "observation_backoff_file", None),
                getattr(self.args, "observation_backoff_seconds", 30.0),
                getattr(self.args, "lane_id", None), getattr(self.args, "generation", None),
            ).hold() as handle:
                # Do not inherit the host lock into gh/ssh descendants. If a
                # scanner is killed, a slow child must not hold the lock and
                # starve every other lane; the parent flock is the authority.
                yield
        except (TimeoutError, ObservationBackoff) as error:
            raise RuntimeError(str(error)) from error

    def _workflow_id(self, discovery: dict[str, Any]) -> int | None:
        # Keep the focused workflow endpoint for the legacy one-name case.
        # GitHub has no multi-workflow runs endpoint, so a list uses the bounded
        # repository runs endpoint and filters exact names in _runs().
        if len(self.workflows) != 1:
            return None
        workflow_name = self.workflows[0]
        cached_id = discovery.get("workflow_id")
        cached_name = discovery.get("workflow_name")
        checked_at = int(discovery.get("workflow_checked_at", 0))
        if (
            isinstance(cached_id, int)
            and cached_name == workflow_name
            and self.now - checked_at < self.args.workflow_cache_ttl
        ):
            return cached_id
        workflows = self._gh(f"repos/{self.args.repo}/actions/workflows?per_page=100")
        for workflow in workflows.get("workflows", []):
            if workflow.get("name") == workflow_name:
                value = workflow.get("id")
                if value is not None:
                    workflow_id = int(value)
                    discovery["workflow_id"] = workflow_id
                    discovery["workflow_name"] = workflow_name
                    discovery["workflow_checked_at"] = self.now
                    return workflow_id
        return None

    def _run_page(
        self, workflow_id: int | None, status: str, page: int
    ) -> list[dict[str, Any]]:
        if workflow_id is None:
            path = (
                f"repos/{self.args.repo}/actions/runs"
                f"?status={status}&per_page={RUNS_PER_PAGE}&page={page}"
            )
        else:
            path = (
                f"repos/{self.args.repo}/actions/workflows/{workflow_id}/runs"
                f"?status={status}&per_page={RUNS_PER_PAGE}&page={page}"
            )
        page_runs = self._gh(path).get("workflow_runs", [])
        if not isinstance(page_runs, list):
            raise ValueError(f"workflow_runs is not a list for {path}")
        return page_runs

    def _runs(self, discovery: dict[str, Any]) -> list[dict[str, Any]]:
        for attempt in range(2):
            workflow_id = self._workflow_id(discovery)
            runs: list[dict[str, Any]] = []
            seen: set[int] = set()
            page_cursors_raw = discovery.get("run_page_cursor")
            page_cursors = page_cursors_raw if isinstance(page_cursors_raw, dict) else {}
            page_sweeps_raw = discovery.get("run_page_sweeps")
            page_sweeps = page_sweeps_raw if isinstance(page_sweeps_raw, dict) else {}
            try:
                # GitHub can report a workflow run as `pending` while its
                # self-hosted job is already `queued`. Include that parent-run
                # state or a demand-driven runner can never observe the job it
                # must register to serve.
                for status in ("pending", "queued", "in_progress"):
                    sweep = int(page_sweeps.get(status, 0))
                    completed_sweep = False
                    pages = [1]
                    newest_page = self._run_page(workflow_id, status, 1)
                    page_sets = [newest_page]
                    if len(newest_page) == RUNS_PER_PAGE and self.args.max_run_pages > 1:
                        cursor = page_cursors.get(status, 2)
                        cursor = cursor if isinstance(cursor, int) and cursor >= 2 else 2
                        for offset in range(self.args.max_run_pages - 1):
                            page = cursor + offset
                            page_runs = self._run_page(workflow_id, status, page)
                            pages.append(page)
                            page_sets.append(page_runs)
                            if len(page_runs) < RUNS_PER_PAGE:
                                page_cursors[status] = 2
                                completed_sweep = True
                                break
                        else:
                            page_cursors[status] = pages[-1] + 1
                    else:
                        page_cursors[status] = 2
                        completed_sweep = True

                    for page, page_runs in zip(pages, page_sets):
                        for run in page_runs:
                            if (
                                not isinstance(run, dict)
                                or run.get("name") not in self.workflow_set
                            ):
                                continue
                            run_id = run.get("id")
                            if not isinstance(run_id, int) or run_id in seen:
                                continue
                            seen.add(run_id)
                            runs.append(
                                {
                                    **run,
                                    "_page_key": f"{status}:{page}",
                                    "_page_sweep": sweep,
                                }
                            )
                    if completed_sweep:
                        page_sweeps[status] = sweep + 1
            except GitHubApiError as error:
                if attempt == 0 and workflow_id is not None and error.status == 404:
                    for key in (
                        "workflow_id",
                        "workflow_name",
                        "workflow_checked_at",
                    ):
                        discovery.pop(key, None)
                    continue
                raise
            discovery["run_page_cursor"] = page_cursors
            discovery["run_page_sweeps"] = page_sweeps
            return runs
        raise RuntimeError("workflow ID recovery exhausted")

    def _merge_group_quota(self) -> int:
        # Namespaces built without the option (in-process callers, older tests)
        # keep the historical selection.
        return max(0, int(getattr(self.args, "merge_group_quota", 0) or 0))

    def _priority_run_id(self) -> int:
        # The run whose job this lane just served (runner.sh passes it on the
        # forced post-serve scan); 0 when absent.
        return max(0, int(getattr(self.args, "priority_run", 0) or 0))

    def _merge_group_order(
        self,
        newest: list[dict[str, Any]],
        served: list[dict[str, Any]],
        state: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """merge_group runs for the quota, oldest (the queue head) first.

        Oldest-first would let a run GitHub never retired hold a quota slot on
        every refresh, so a run older than --oldest-reserve-max-age is left to
        the rotation, and a run whose last job read showed no queued or
        running job goes after every other group: it takes a quota slot only
        when one is spare, and the rotation (or that spare slot) re-reads it.
        A run read idle only once returns to queue order after
        MERGE_GROUP_IDLE_RECHECK_SECS, so a head read in the gap before its
        dependent job is listed is back within minutes; a run read idle again
        is re-read, after the live groups, on a doubling interval.
        """
        now = int(getattr(self, "now", 0) or 0)
        max_age = int(getattr(self.args, "oldest_reserve_max_age", 0) or 0)
        idle_raw = state.get(MERGE_GROUP_IDLE_KEY)
        idle = idle_raw if isinstance(idle_raw, dict) else {}
        groups = [
            run for run in sorted(newest, key=_created_key)
            if run.get("event") == "merge_group" and run not in served
            and not (now and max_age and _age_seconds(_created_key(run), now) > max_age)
        ]
        front: list[dict[str, Any]] = []
        due: list[dict[str, Any]] = []
        back: list[dict[str, Any]] = []
        for run in groups:
            record = _idle_record(idle.get(str(int(run["id"]))))
            if record is None:
                front.append(run)
                continue
            at, count = record
            if count <= 1 and now - at >= MERGE_GROUP_IDLE_RECHECK_SECS:
                front.append(run)
            elif now - at >= min(
                MERGE_GROUP_IDLE_RECHECK_SECS * 2 ** (count - 1),
                MERGE_GROUP_IDLE_RECHECK_CAP_SECS,
            ):
                due.append(run)
            else:
                back.append(run)
        return front + due + back

    def _note_merge_group_jobs(
        self, state: dict[str, Any], run: dict[str, Any], jobs: list[Any]
    ) -> None:
        """Record whether a merge_group run's last job read had live work."""
        if run.get("event") != "merge_group":
            return
        idle_raw = state.get(MERGE_GROUP_IDLE_KEY)
        idle = dict(idle_raw) if isinstance(idle_raw, dict) else {}
        now = int(getattr(self, "now", 0) or 0)

        def active(job: Any) -> bool:
            if not isinstance(job, dict):
                return False
            if str(job.get("status", "")).lower() != "completed":
                return True
            completed = job.get("completed_at")
            return bool(completed) and (
                _age_seconds(str(completed), now) < MERGE_GROUP_IDLE_GRACE_SECS
            )

        live = any(active(job) for job in jobs)
        key = str(int(run["id"]))
        if live:
            idle.pop(key, None)
        else:
            previous = _idle_record(idle.get(key))
            idle[key] = {"at": now, "count": (previous[1] if previous else 0) + 1}
        cap = int(getattr(self.args, "page_offset_cap", 64) or 64)
        if len(idle) > cap:
            idle = dict(sorted(
                idle.items(), key=lambda item: (_idle_record(item[1]) or (0, 0))[0]
            )[-cap:])
        state[MERGE_GROUP_IDLE_KEY] = idle

    def _oldest_reservable(self, backlog: list[dict[str, Any]]) -> dict[str, Any] | None:
        now = int(getattr(self, "now", 0) or 0)
        max_age = int(getattr(self.args, "oldest_reserve_max_age", 0) or 0)
        if now and max_age:
            backlog = [
                run for run in backlog
                if _age_seconds(_created_key(run), now) <= max_age
            ]
        return min(backlog, key=_created_key) if backlog else None

    def _reservation_fires(
        self, newest: list[dict[str, Any]], state: dict[str, Any]
    ) -> bool:
        """Whether the oldest-backlog slot will be spent this sweep, judged
        before the merge-group runs are set aside (the oldest backlog run is
        the same unless it is itself a merge-group run, which needs no slot)."""
        oldest = self._oldest_reservable(newest[self.args.newest_quota:])
        if oldest is None:
            return False
        now = int(getattr(self, "now", 0) or 0)
        interval = int(getattr(self.args, "negative_ttl", 0) or 0)
        reserved_raw = state.get("oldest_reserved_at")
        if isinstance(reserved_raw, dict):
            at = reserved_raw.get(str(int(oldest["id"])))
            if isinstance(at, int) and now - at < interval:
                return False
        return True

    def _candidate_runs(
        self, runs: list[dict[str, Any]], state: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[int]]:
        newest = sorted(runs, key=_created_key, reverse=True)
        # A merge-queue run is the work the whole queue waits on, and its second
        # job (a dependent job queued when the first ends) appears long after the
        # run was created, when newer PR runs already outrank it by age. Fetch
        # the oldest merge_group runs on every refresh, outside the rotation:
        # live groups were created in queue order, and the oldest is the head
        # that gates every group behind it. Taking the newest dropped the head
        # once three groups were live (Vellum #1022 on 2026-12-06, whose
        # sterile-consumer job sat queued for an hour outside the quota).
        # They are paid for from the same job-fetch cap (the API-call budget is
        # unchanged) and always leave one slot for the rotation.
        # Every refresh keeps at least one rotating slot, so a busy merge queue
        # (Pulp builds up to five groups) cannot starve the PR backlog. When the
        # oldest-run reservation will fire this sweep it costs a slot too.
        reservation = 1 if self._reservation_fires(newest, state) else 0
        # The run whose job the lane just served goes first: a dependent job
        # it queued as that job ended exists nowhere else, and the run (as old
        # as its proof) would otherwise wait for its turn in the rotation. It
        # takes one of the newest-run slots, so the merge-group quota, the
        # oldest-run reservation and the rotating slot keep theirs.
        priority_run_id = self._priority_run_id()
        served = [
            run for run in newest if priority_run_id and int(run["id"]) == priority_run_id
        ][:1]
        merge_quota = min(
            self._merge_group_quota(),
            max(0, self.args.max_job_fetches - max(self.args.newest_quota, len(served))
                - reservation - 1),
        )
        priority = served + self._merge_group_order(newest, served, state)[:merge_quota]
        priority_ids = {int(run["id"]) for run in priority}
        latency = priority + [
            run for run in newest if int(run["id"]) not in priority_ids
        ][: max(0, self.args.newest_quota - len(served))]
        latency_ids = {int(run["id"]) for run in latency}
        backlog = [
            run for run in runs if int(run["id"]) not in latency_ids
        ]
        if not backlog:
            return latency, []

        # Reserve one slot for the globally oldest queued run on every
        # bounded sweep. The rotating page/group cursor still provides
        # breadth, while this reservation prevents an old run from remaining
        # invisible when the backlog grows faster than the cursor reaches it.
        # A run older than --oldest-reserve-max-age (a closed PR's run GitHub
        # never retired, a phantom) cannot be live demand worth a guaranteed
        # slot on every refresh; it stays in the rotation but is not reserved.
        oldest = self._oldest_reservable(backlog)
        oldest_id = int(oldest["id"]) if oldest is not None else -1

        groups: dict[str, list[dict[str, Any]]] = {}
        for run in backlog:
            key = str(run.get("_page_key") or "legacy")
            groups.setdefault(key, []).append(run)
        for group in groups.values():
            group.sort(key=_created_key)

        offsets_raw = state.get("run_item_offsets")
        offsets = offsets_raw if isinstance(offsets_raw, dict) else {}
        offset_tick = int(state.get("run_offset_tick", 0)) + 1
        group_keys = sorted(groups)
        # Page 1 already contributes the latency quota on every refresh. Spend
        # the bounded backlog fetch capacity on the rotating older page when one
        # is present, and persist an independent offset for that exact
        # status/page. Otherwise a page change makes a run-ID cursor disappear
        # and restarts at the same first three entries forever.
        older_keys = [key for key in group_keys if not key.endswith(":1")]
        eligible_keys = older_keys or group_keys
        group_start = int(state.get("run_group_cursor", 0)) % len(eligible_keys)
        key = eligible_keys[group_start]
        group = groups[key]
        capacity = self.args.max_job_fetches - len(latency)
        selected: list[dict[str, Any]] = []
        # Always reserve one slot for the globally oldest backlog run, even on
        # a full page, so it cannot sit outside the rotating offset forever.
        # The remaining slots keep rotating. Re-fetching the same oldest run
        # on every sweep would only repeat an answer the negative cache already
        # holds and would cut rotation throughput by one slot per sweep, so the
        # reservation is spent on a run at most once per negative-cache TTL.
        # The record is keyed by run ID because each sweep sees a different
        # older page, so the oldest visible run alternates between pages.
        now = int(getattr(self, "now", 0) or 0)
        interval = int(getattr(self.args, "negative_ttl", 0) or 0)
        reserved_raw = state.get("oldest_reserved_at")
        reserved_at = {
            str(run_id): int(at)
            for run_id, at in (
                reserved_raw.items() if isinstance(reserved_raw, dict) else ()
            )
            if isinstance(at, int) and now - at < interval
        }
        # The reservation yields to the rotation: at least one slot rotates.
        reserved_oldest = (
            oldest is not None and capacity > 1 and str(oldest_id) not in reserved_at
        )
        if reserved_oldest:
            selected.append(oldest)
            reserved_at[str(oldest_id)] = now
        cap = int(getattr(self.args, "page_offset_cap", 64) or 64)
        if len(reserved_at) > cap:
            reserved_at = dict(
                sorted(reserved_at.items(), key=lambda item: item[1])[-cap:]
            )
        state["oldest_reserved_at"] = reserved_at
        entry = offsets.get(key)
        if isinstance(entry, dict):
            offset = int(entry.get("offset", 0)) % len(group)
        elif isinstance(entry, int):
            offset = entry % len(group)
        else:
            # An evicted page must not restart at zero on the next sweep. The
            # bounded per-status sweep survives offset-map pruning and advances
            # by the backlog capacity, which is coprime to the 100-run page.
            sweep = int(group[0].get("_page_sweep", 0))
            offset = (sweep * capacity) % len(group)
        consumed = 0
        for step in range(len(group)):
            if len(selected) >= capacity:
                break
            consumed += 1
            candidate = group[(offset + step) % len(group)]
            if not reserved_oldest or int(candidate["id"]) != oldest_id:
                selected.append(candidate)
        offsets[key] = {
            "offset": (offset + consumed) % len(group),
            "last_seen": offset_tick,
        }
        if len(offsets) > self.args.page_offset_cap:
            keep = sorted(
                offsets,
                key=lambda item: (
                    int(offsets[item].get("last_seen", 0))
                    if isinstance(offsets[item], dict)
                    else 0,
                    item,
                ),
                reverse=True,
            )[: self.args.page_offset_cap]
            offsets = {item: offsets[item] for item in keep}
        state["run_item_offsets"] = offsets
        state["run_offset_tick"] = offset_tick
        state["run_group_cursor"] = (group_start + 1) % len(eligible_keys)
        return [*latency, *selected], [int(run["id"]) for run in selected]

    def _carried_runs(
        self, runs: list[dict[str, Any]], discovery: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Runs whose last job read showed a queued job and that have not changed.

        The bounded selection reads at most --max-job-fetches runs per
        discovery, so a run that is neither among the newest, nor inside the
        merge-group quota, nor at the rotation's cursor is invisible for that
        snapshot. A queued job in such a run used to drop out of demand until
        the rotation came back to it, and with every older group and newer run
        holding the slots that took an hour or more (a Vellum merge-group GPU
        job on 2026-12-17 read zero demand for its tier while it stayed queued).
        GitHub moves a run's `updated_at` whenever one of its jobs is queued,
        starts, completes or is cancelled, so a run listed with the same
        `updated_at` and status as when its jobs were read still holds the
        queued job that read saw. Its previous read is carried into this
        snapshot instead of being dropped: no API call, no fetch slot, and the
        slots it would have used go to runs nobody has read.

        Only presence is carried: a run whose last read showed no queued job is
        selected exactly as before. A run past --oldest-reserve-max-age is never
        carried (the bound that keeps a never-retired run from holding a slot).
        """
        if not int(getattr(self.args, "carry_queued_reads", 1) or 0):
            return []
        previous_raw = discovery.get("runs")
        if not isinstance(previous_raw, list):
            return []
        previous: dict[int, dict[str, Any]] = {}
        for run in previous_raw:
            if isinstance(run, dict) and isinstance(run.get("id"), int):
                previous[run["id"]] = run
        now = int(getattr(self, "now", 0) or 0)
        max_age = int(getattr(self.args, "oldest_reserve_max_age", 0) or 0)
        carried: list[dict[str, Any]] = []
        for run in runs:
            earlier = previous.get(int(run["id"]))
            if earlier is None:
                continue
            updated = run.get("updated_at")
            if not isinstance(updated, str) or not updated:
                continue
            if earlier.get("updated_at") != updated or earlier.get("status") != run.get("status"):
                continue
            jobs = earlier.get("_jobs")
            if not isinstance(jobs, list) or not any(
                isinstance(job, dict) and str(job.get("status", "")).lower() == "queued"
                for job in jobs
            ):
                continue
            if now and max_age and _age_seconds(_created_key(run), now) > max_age:
                continue
            carried.append({**run, "_jobs": jobs, "_carried": True})
        return carried

    def _discover(self) -> list[dict[str, Any]]:
        # Claim a single flight under the short discovery lock.  The marker is
        # deliberately separate from that lock: the owner releases the lock
        # before doing any GitHub work, while other lanes wait lock-free for the
        # published snapshot.
        while True:
            with self._discovery_lock():
                discovery = self._load_json(
                    self.discovery_path,
                    {"cursor_run_id": None, "run_page_cursor": {}},
                )
                fetched_at = int(discovery.get("fetched_at", 0))
                cached_runs = discovery.get("runs")
                if (
                    not self.args.force_refresh
                    and isinstance(cached_runs, list)
                    and self.now - fetched_at < self.args.discovery_ttl
                ):
                    return cached_runs
                try:
                    fd = os.open(
                        self.discovery_fetch_path,
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                        0o600,
                    )
                except FileExistsError:
                    fd = -1
                if fd >= 0:
                    # The owner's pid lets a waiter tell a fetch in flight
                    # from one whose owner was killed.
                    os.write(fd, str(os.getpid()).encode())
                    os.close(fd)
                    break
                try:
                    stale = time.time() - self.discovery_fetch_path.stat().st_mtime
                except OSError:
                    stale = 0
                if (
                    stale > self.args.observation_lock_timeout
                    or self._fetch_owner_gone()
                ):
                    try:
                        self.discovery_fetch_path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
            if time.monotonic() >= self.lock_deadline:
                raise RuntimeError("queue discovery fetch did not complete before observation deadline")
            time.sleep(0.05)

        # GitHub calls happen outside both the shared discovery lock and the
        # host-global observation flock. Only the final snapshot publication is
        # serialized, so a slow fetch cannot block another lane's claim.
        self.now = int(time.time())
        self.api_calls = 0
        try:
            self._preflight_identity()
            runs = self._runs(discovery)
            carried = self._carried_runs(runs, discovery)
            carried_ids = {int(run["id"]) for run in carried}
            candidates, backlog_ids = self._candidate_runs(
                [run for run in runs if int(run["id"]) not in carried_ids], discovery
            )
            discovered: list[dict[str, Any]] = []
            for run in candidates[: self.args.max_job_fetches]:
                run_id = int(run["id"])
                jobs = self._gh(
                    f"repos/{self.args.repo}/actions/runs/{run_id}"
                    "/jobs?filter=latest&per_page=100"
                ).get("jobs", [])
                if not isinstance(jobs, list):
                    raise ValueError(f"jobs is not a list for run {run_id}")
                discovered.append({**run, "_jobs": jobs})
                self._note_merge_group_jobs(discovery, run, jobs)
            discovered.extend(carried)
            # Forget idle records of runs that are no longer listed.
            idle_raw = discovery.get(MERGE_GROUP_IDLE_KEY)
            if isinstance(idle_raw, dict):
                listed = {str(int(run["id"])) for run in runs}
                discovery[MERGE_GROUP_IDLE_KEY] = {
                    key: at for key, at in idle_raw.items() if key in listed
                }

            discovery["fetched_at"] = int(time.time())
            discovery["runs"] = discovered
            with self._observation_lock():
                self._save_json(self.discovery_path, discovery)
            return discovered
        finally:
            try:
                self.discovery_fetch_path.unlink()
            except FileNotFoundError:
                pass

    def _fetch_owner_gone(self) -> bool:
        """Whether the single-flight marker names a process that no longer
        exists. A marker with no readable pid (an older writer, or one killed
        between creating and writing it) is judged by age alone."""
        try:
            pid = int(self.discovery_fetch_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return False
        if pid <= 0 or pid == os.getpid():
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    def _scan_locked(self) -> int:
        runs = self._discover()
        candidates = runs
        backlog_ids: list[int] = []
        negative_raw = self.state.get("negative")
        negative = negative_raw if isinstance(negative_raw, dict) else {}
        negative = {
            key: value
            for key, value in negative.items()
            if isinstance(value, dict)
            and self.now - int(value.get("checked_at", 0)) < self.args.negative_ttl
        }

        last_backlog_id: int | None = None
        matches = 0
        detail = DemandDetail(
            short_jobs=parse_short_jobs(getattr(self.args, "short_jobs", "")),
            group_age_max_secs=int(getattr(self.args, "oldest_reserve_max_age", 0) or 0),
        )
        matched_job_ids: set[int] = set()
        backlog_id_set = set(backlog_ids)
        for run in candidates:
            run_id = int(run["id"])
            cached = negative.get(str(run_id))
            if (
                cached
                and cached.get("updated_at") == run.get("updated_at")
                and self.now - int(cached.get("checked_at", 0)) < self.args.negative_ttl
            ):
                if run_id in backlog_id_set:
                    last_backlog_id = run_id
                continue
            if run_id in backlog_id_set:
                last_backlog_id = run_id
            jobs = run.get("_jobs", [])
            if not isinstance(jobs, list):
                raise ValueError(f"jobs is not a list for run {run_id}")
            run_matches = 0
            for job in jobs:
                if isinstance(job, dict):
                    self._note_started(detail, run, job)
                if (
                    not isinstance(job, dict)
                    or str(job.get("status", "")).lower() not in self.job_statuses
                ):
                    continue
                timestamp = str(
                    job.get("created_at")
                    or job.get("started_at")
                    or run.get("updated_at")
                    or run.get("created_at")
                    or ""
                )
                if not _fresh(timestamp, self.args.max_age_seconds):
                    continue
                if not _old_enough(timestamp, self.args.min_age_seconds, self.now):
                    continue
                if (
                    self.exclude_assigned
                    and job.get("status") == "in_progress"
                    and job.get("runner_name")
                ):
                    # Already assigned to a runner, so it is being served and
                    # does not need another slot. Only unassigned work is demand.
                    continue
                job_labels = {
                    str(label).lower() for label in job.get("labels", []) if str(label)
                }
                if self.args.match_labels and (
                    not job_labels or not job_labels.issubset(self.labels)
                ):
                    continue
                if not self.args.match_labels or job_labels:
                    job_id = job.get("id")
                    if isinstance(job_id, int):
                        if job_id in matched_job_ids:
                            continue
                        matched_job_ids.add(job_id)
                    run_matches += 1
                    detail.add(run, job)
            if run_matches:
                matches += run_matches
                negative.pop(str(run_id), None)
                continue
            negative[str(run_id)] = {
                "checked_at": self.now,
                "updated_at": run.get("updated_at"),
            }

        cursor = last_backlog_id
        if cursor is None and isinstance(self.state.get("cursor_run_id"), int):
            cursor = self.state["cursor_run_id"]
        self._save_state(cursor, negative)
        # Slot priority's input: the event class and age of what was counted,
        # from the runs and jobs read above (no further call).
        if getattr(self.args, "detail_file", None):
            detail.write(self.args.detail_file)
        # Diagnostics and the (default-off) inversion detector read the same
        # detail; both only append to the lane's event log.
        queue_head_inversion.record_from_args(detail.as_dict(), self.args)
        return matches

    def _note_started(self, detail: DemandDetail, run: dict, job: dict) -> None:
        """Jobs with this scan's labels that already hold a runner (inversion evidence)."""
        if str(job.get("status", "")).lower() not in {"in_progress", "completed"}:
            return
        if not job.get("runner_name") or not job.get("started_at"):
            return
        labels = set(job_labels(job))
        if self.args.match_labels and (not labels or not labels.issubset(self.labels)):
            return
        detail.note_started(run, job)

    def scan(self) -> int:
        with self._state_lock():
            return self._scan_locked()


# The settings the fleet API budget check reads. Rendered lanes set none of
# them, so these are what a lane runs with; the profile validator reads them.
BUDGET_DEFAULTS = {
    "TARTCI_QUEUE_RUN_PAGES": 2,
    "TARTCI_QUEUE_JOB_FETCHES": 5,
    "TARTCI_QUEUE_DISCOVERY_TTL_SECS": 160,
    "TARTCI_QUEUE_EXPECTED_FLEET_HOSTS": 3,
    "TARTCI_QUEUE_EXPECTED_DISCOVERY_NAMESPACES": 4,
    "TARTCI_QUEUE_FLEET_API_BUDGET_PER_HOUR": 4000,
}


def scan_maximum_calls(max_run_pages: int, max_job_fetches: int) -> int:
    """Most API calls one discovery makes.

    One workflow lookup, three status page windows, and job fetches. Two more
    calls are reserved for the bounded stale-workflow-ID recovery: the failed
    status request plus the replacement workflow lookup.
    """
    return 3 + (3 * max_run_pages) + max_job_fetches


def fleet_discovery_calls_per_hour(
    *,
    discovery_ttl: int,
    maximum_calls: int,
    expected_fleet_hosts: int,
    expected_discovery_namespaces: int,
    forced_discoveries_per_hour: int,
) -> int:
    """Fleet-wide discovery calls an hour, checked against the fleet API budget.

    The profile validator (macos_fleet_lanes.py) calls this too, so a rendered
    lane that would fail the argument check is refused before it ships.
    """
    return (
        ceil(3600 / discovery_ttl)
        * maximum_calls
        * expected_fleet_hosts
        * expected_discovery_namespaces
        # Uncached discoveries outside the TTL cadence (a lane's post-serve
        # refresh), fleet-wide, each a full discovery.
        + forced_discoveries_per_hour * maximum_calls
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument(
        "--workflow",
        required=True,
        action="append",
        help=(
            "exact workflow name to scan; repeat for one shared-label lane "
            "serving multiple workflows"
        ),
    )
    parser.add_argument("--labels", required=True)
    parser.add_argument("--job-statuses", default="queued")
    parser.add_argument("--state-file", required=True)
    parser.add_argument(
        "--shared-cache-file",
        default=os.environ.get("TARTCI_SHARED_QUEUE_CACHE")
        or str(Path.home() / ".tartci/state/queue-discovery.json"),
    )
    parser.add_argument(
        "--observation-lock-file",
        default=os.environ.get("TARTCI_QUEUE_OBSERVATION_LOCK_FILE")
        or str(Path.home() / ".tartci/state/queue-observation.lock"),
        help="host-global lock shared by all queue-observation namespaces",
    )
    parser.add_argument(
        "--observation-lock-timeout",
        type=float,
        default=float(
            os.environ.get("TARTCI_QUEUE_OBSERVATION_LOCK_TIMEOUT_SECS", "120")
        ),
        help="seconds to wait for the host-global observation lock",
    )
    parser.add_argument("--observation-backoff-file", default=os.environ.get("TARTCI_QUEUE_OBSERVATION_BACKOFF_FILE"))
    parser.add_argument("--observation-backoff-seconds", type=float, default=float(os.environ.get("TARTCI_QUEUE_OBSERVATION_BACKOFF_SECS", "30")))
    parser.add_argument("--provider", required=True)
    parser.add_argument(
        "--lane-id",
        default=os.environ.get("TARTCI_QUEUE_LANE_ID")
        or os.environ.get("TARTCI_RUNNER_SLOT")
        or f"supervisor-{os.getppid()}",
    )
    parser.add_argument("--generation", default=os.environ.get("TARTCI_GENERATION") or "unknown")
    parser.add_argument("--gh-cli", default=os.environ.get("TARTCI_GH_CLI") or "gh")
    parser.add_argument("--gh-timeout", type=int, default=int(os.environ.get("TARTCI_GH_TIMEOUT_SECS", "15")))
    parser.add_argument("--max-run-pages", type=int, default=int(os.environ.get("TARTCI_QUEUE_RUN_PAGES", str(BUDGET_DEFAULTS["TARTCI_QUEUE_RUN_PAGES"]))))
    parser.add_argument("--max-job-fetches", type=int, default=int(os.environ.get("TARTCI_QUEUE_JOB_FETCHES", str(BUDGET_DEFAULTS["TARTCI_QUEUE_JOB_FETCHES"]))))
    parser.add_argument(
        "--merge-group-quota",
        type=int,
        default=int(os.environ.get("TARTCI_QUEUE_MERGE_GROUP_QUOTA", "0")),
        help="oldest merge_group runs whose jobs are read on every refresh, taken "
        "from --max-job-fetches (0, the default, keeps the newest-then-rotation order)",
    )
    parser.add_argument(
        "--carry-queued-reads",
        type=int,
        choices=(0, 1),
        default=int(os.environ.get("TARTCI_QUEUE_CARRY_QUEUED_READS", "1")),
        help="carry an unchanged run's last job read that showed a queued job into "
        "the next snapshot, at no API cost (0 turns it off; the rollback switch)",
    )
    parser.add_argument(
        "--priority-run",
        type=int,
        default=0,
        help="a run id whose jobs this refresh reads first, from the same "
        "--max-job-fetches cap (the run whose job the lane just served)",
    )
    parser.add_argument(
        "--oldest-reserve-max-age",
        type=int,
        default=int(os.environ.get("TARTCI_QUEUE_OLDEST_RESERVE_MAX_AGE_SECS", "172800")),
        help="the reserved oldest-backlog slot skips runs older than this many seconds "
        "(0 disables)",
    )
    parser.add_argument("--newest-quota", type=int, default=int(os.environ.get("TARTCI_QUEUE_NEWEST_QUOTA", "2")))
    parser.add_argument("--max-api-calls", type=int, default=int(os.environ.get("TARTCI_QUEUE_MAX_API_CALLS", "14")))
    parser.add_argument("--workflow-cache-ttl", type=int, default=int(os.environ.get("TARTCI_QUEUE_WORKFLOW_CACHE_TTL_SECS", "86400")))
    parser.add_argument("--discovery-ttl", type=int, default=int(os.environ.get("TARTCI_QUEUE_DISCOVERY_TTL_SECS", str(BUDGET_DEFAULTS["TARTCI_QUEUE_DISCOVERY_TTL_SECS"]))))
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="ignore a shared discovery cache hit for this safety-critical scan",
    )
    parser.add_argument("--expected-fleet-hosts", type=int, default=int(os.environ.get("TARTCI_QUEUE_EXPECTED_FLEET_HOSTS", str(BUDGET_DEFAULTS["TARTCI_QUEUE_EXPECTED_FLEET_HOSTS"]))))
    parser.add_argument("--expected-discovery-namespaces", type=int, default=int(os.environ.get("TARTCI_QUEUE_EXPECTED_DISCOVERY_NAMESPACES", str(BUDGET_DEFAULTS["TARTCI_QUEUE_EXPECTED_DISCOVERY_NAMESPACES"]))))
    parser.add_argument("--page-offset-cap", type=int, default=int(os.environ.get("TARTCI_QUEUE_PAGE_OFFSET_CAP", "64")))
    # ghapp's installation core limit is 12,500/hour. Keep discovery below
    # 4,000 so at least 8,500 calls remain for Actions, registration, and
    # operator traffic instead of consuming the installation's full allowance.
    parser.add_argument("--fleet-api-budget-per-hour", type=int, default=int(os.environ.get("TARTCI_QUEUE_FLEET_API_BUDGET_PER_HOUR", str(BUDGET_DEFAULTS["TARTCI_QUEUE_FLEET_API_BUDGET_PER_HOUR"]))))
    parser.add_argument("--stagger-max-seconds", type=int, default=int(os.environ.get("TARTCI_QUEUE_STAGGER_MAX_SECS", "4")))
    parser.add_argument(
        "--forced-discoveries-per-hour",
        type=int,
        default=int(os.environ.get("TARTCI_QUEUE_FORCED_DISCOVERIES_PER_HOUR", "0")),
        help="fleet-wide uncached discoveries an hour outside the TTL cadence "
        "(post-serve refreshes), counted in the fleet API budget check",
    )
    parser.add_argument("--negative-ttl", type=int, default=int(os.environ.get("TARTCI_QUEUE_NEGATIVE_TTL_SECS", "30")))
    parser.add_argument("--max-age-seconds", type=int, default=0)
    parser.add_argument(
        "--detail-file",
        help="also write the matched jobs' event classes and oldest created_at here "
        "(scripts/slot_demand.py); makes no extra API call",
    )
    queue_head_inversion.add_cli_args(parser)
    parser.add_argument(
        "--short-jobs",
        default=os.environ.get("TARTCI_SHORT_JOBS", ""),
        help="`workflow|job` lines naming the lane's short jobs; the detail file "
        "then counts them per class (slot priority's short-job-first rule)",
    )
    parser.add_argument("--min-age-seconds", type=int, default=0)
    parser.add_argument("--match-labels", type=int, choices=(0, 1), default=1)
    # Off by default: changing what counts as demand is a scheduling decision,
    # so a caller opts in per lane rather than inheriting it by upgrade.
    parser.add_argument("--exclude-assigned", type=int, choices=(0, 1), default=0)
    parser.add_argument(
        "--check-args",
        action="store_true",
        help="validate the arguments and environment, then exit 0 (or 2 on a "
        "refusal) without any lock, file write or GitHub call; self-update runs "
        "each lane's scan command this way before it accepts a generation",
    )
    args = parser.parse_args()
    for field in (
        "gh_timeout",
        "max_run_pages",
        "max_job_fetches",
        "newest_quota",
        "max_api_calls",
        "workflow_cache_ttl",
        "discovery_ttl",
        "expected_fleet_hosts",
        "expected_discovery_namespaces",
        "page_offset_cap",
        "fleet_api_budget_per_hour",
        "negative_ttl",
    ):
        if getattr(args, field) <= 0:
            parser.error(f"--{field.replace('_', '-')} must be positive")
    if args.stagger_max_seconds < 0:
        parser.error("--stagger-max-seconds must be non-negative")
    if (
        not math.isfinite(args.observation_lock_timeout)
        or args.observation_lock_timeout <= 0
    ):
        parser.error("--observation-lock-timeout must be positive")
    if args.forced_discoveries_per_hour < 0:
        parser.error("--forced-discoveries-per-hour must be non-negative")
    if args.min_age_seconds < 0:
        parser.error("--min-age-seconds must be non-negative")
    if args.observation_backoff_file is None:
        args.observation_backoff_file = str(Path(args.observation_lock_file).with_name("queue-observation-backoff.json"))
    if not math.isfinite(args.observation_backoff_seconds) or args.observation_backoff_seconds <= 0:
        parser.error("--observation-backoff-seconds must be positive")
    statuses = {
        status.strip().lower()
        for status in args.job_statuses.split(",")
        if status.strip()
    }
    if not statuses or not statuses.issubset({"queued", "in_progress"}):
        parser.error("--job-statuses must contain queued and/or in_progress")
    if args.newest_quota >= args.max_job_fetches:
        parser.error("--newest-quota must be less than --max-job-fetches")
    # One workflow lookup, three status page windows, and job fetches. Reserve
    # two more calls for the bounded stale-workflow-ID recovery: the failed
    # status request plus the replacement workflow lookup.
    maximum_calls = scan_maximum_calls(args.max_run_pages, args.max_job_fetches)
    if maximum_calls > args.max_api_calls:
        parser.error(
            "--max-api-calls must cover workflow lookup, run pages, and job fetches "
            f"({maximum_calls} required)"
        )
    fleet_calls_per_hour = fleet_discovery_calls_per_hour(
        discovery_ttl=args.discovery_ttl,
        maximum_calls=maximum_calls,
        expected_fleet_hosts=args.expected_fleet_hosts,
        expected_discovery_namespaces=args.expected_discovery_namespaces,
        forced_discoveries_per_hour=args.forced_discoveries_per_hour,
    )
    if fleet_calls_per_hour > args.fleet_api_budget_per_hour:
        parser.error(
            "shared discovery settings exceed fleet API budget "
            f"({fleet_calls_per_hour} > {args.fleet_api_budget_per_hour} calls/hour)"
        )
    return args


def _env_lines(value: str) -> list[str]:
    return [line.rstrip("\r") for line in value.splitlines() if line.rstrip("\r")]


def lane_scan_argvs(env: dict[str, str]) -> list[list[str]]:
    """The queue_scan.py arguments a tart-macos lane passes, from its rendered
    environment, as providers/tart-macos/runner.sh builds them: the lane scan
    (`queued_work`, or one `tier_queued_work` per tier class) and, when the
    lane yields to a priority workflow, `priority_demand`. Every budget
    setting is read from the environment, so these with that environment
    are what the lane's scans parse.
    """
    repo = env.get("TARTCI_RUNNER_REPO") or env.get("PULP_RUNNER_REPO") or "Generous-Corp/pulp"
    labels = (env.get("TARTCI_RUNNER_LABELS") or env.get("PULP_RUNNER_LABELS")
              or "self-hosted,macOS,ARM64,pulp-build-vm")
    lane_id = env.get("TARTCI_QUEUE_LANE_ID") or "lane"
    state_dir = env.get("TARTCI_STATE_DIR") or "."
    home = env.get("HOME") or str(Path.home())
    cache = env.get("TARTCI_SHARED_QUEUE_CACHE") or f"{home}/.tartci/state/queue-discovery.json"
    min_age = env.get("TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS") or "0"
    event_log = env.get("TARTCI_EVENT_LOG") or ""
    common = ["--state-file", f"{state_dir}/queue-scan.json", "--shared-cache-file", cache,
              "--max-age-seconds", "0", "--min-age-seconds", min_age]
    argvs: list[list[str]] = []
    tiers: dict[str, list[str]] = {}
    for entry in _env_lines(env.get("TARTCI_RUNNER_WORKFLOW_TIERS") or ""):
        tier, _, workflow = entry.partition("|")
        tiers.setdefault(tier, []).append(workflow)
    if tiers:
        for tier, workflows in tiers.items():
            argvs.append(["--repo", repo, *(arg for w in workflows for arg in ("--workflow", w)),
                          "--labels", f"{labels},{tier}", "--event-log", event_log,
                          "--provider", "tart-macos-tier", "--lane-id", f"{lane_id}-{tier}",
                          *common, "--match-labels", "1"])
    else:
        workflows = (_env_lines(env.get("TARTCI_RUNNER_WORKFLOW_NAMES") or "")
                     or [env.get("TARTCI_RUNNER_WORKFLOW_NAME") or "Build and Test"])
        argvs.append(["--repo", repo, *(arg for w in workflows for arg in ("--workflow", w)),
                      "--event-log", event_log, "--labels", labels, "--provider", "tart-macos",
                      "--lane-id", lane_id, *common, "--match-labels", "1"])
    yield_workflow = env.get("TARTCI_YIELD_TO_WORKFLOW_NAME") or ""
    if yield_workflow:
        yield_labels = env.get("TARTCI_YIELD_TO_LABELS") or ""
        # A merge-group selection scans the narrower merge_group_labels set
        # under its own lane id and state file (runner.sh priority_demand).
        variants = [(yield_labels, "")]
        mg_labels = env.get("TARTCI_YIELD_TO_LABELS_MERGE_GROUP") or ""
        if mg_labels and mg_labels != yield_labels:
            variants.append((mg_labels, "-merge-group"))
        # A release selection does the same with release_labels.
        release_labels = env.get("TARTCI_YIELD_TO_LABELS_RELEASE") or ""
        if release_labels and release_labels != yield_labels:
            variants.append((release_labels, "-release"))
        for scan_labels, suffix in variants:
            argvs.append(["--repo", env.get("TARTCI_YIELD_TO_REPO") or repo,
                          "--workflow", yield_workflow,
                          "--labels", scan_labels,
                          "--job-statuses", "queued,in_progress",
                          "--provider", "tart-macos-priority",
                          "--exclude-assigned", "1", "--lane-id", f"{lane_id}-priority{suffix}",
                          "--state-file", f"{state_dir}/priority-queue-scan{suffix}.json",
                          "--shared-cache-file", cache, "--max-age-seconds", "0",
                          "--match-labels", "1"])
    return argvs


def check_args_exit() -> int | None:
    """Exit status for `--check-args`, or None when it was not given.

    A malformed numeric environment value fails while argparse builds its
    defaults, before parse_args can report it, as a ValueError. The lane's
    scan fails the same way on every poll, so it is a refusal too (2).
    """
    if "--check-args" not in os.sys.argv[1:]:
        return None
    try:
        parse_args()
    except ValueError as exc:
        print(f"queue_scan.py: error: {exc}", file=os.sys.stderr)
        return 2
    return 0


def main() -> int:
    checked = check_args_exit()
    if checked is not None:
        return checked
    args = parse_args()
    scanner: QueueScanner | None = None
    try:
        if args.stagger_max_seconds:
            identity = "\0".join(
                (
                    args.repo,
                    "\0".join(sorted(dict.fromkeys(args.workflow))),
                    args.labels,
                    args.provider,
                    args.lane_id,
                )
            )
            delay_ms = zlib.crc32(identity.encode("utf-8")) % (
                args.stagger_max_seconds * 1000
            )
            time.sleep(delay_ms / 1000)
        scanner = QueueScanner(args)
        count = scanner.scan()
    except AuthPreflightError as exc:
        if scanner is not None:
            scanner.record_timeout(exc)
        print(f"queue scan failed ({args.provider}): {exc}", file=os.sys.stderr)
        return 1
    except (
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        if scanner is not None:
            scanner.record_timeout(exc)
        probed = scanner.identity if scanner is not None else None
        print(
            f"queue scan failed ({args.provider}): "
            f"{classify_failure(str(exc), probed)}",
            file=os.sys.stderr,
        )
        return 1
    print(count)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

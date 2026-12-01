#!/usr/bin/env python3
"""Tell the owner when a job for a Linux fleet lane has been queued too long.

A [[linux_lane]] (scripts/macos_fleet_lanes.py) serves one workflow of one
repository with no hosted fallback. When the lane is down, unloaded, or its
golden fails its checks, that workflow's jobs stay queued (GitHub fails a
self-hosted job only after 24 hours) and the repository's required check sits
pending with nothing reporting it. This is that report.

The launchd watchdog calls `alert_pass` on every pass, on every fleet host, so
a lane whose own host is down is still reported by its peers. At most every
READ_SECS this host lists each enabled Linux lane's queued and in-progress
runs of the lane's workflow and their jobs. A job still `queued`, requesting
exactly the lane's labels, created more than the lane's
`queued_alarm_seconds` ago, is overdue. The owner is told once per episode
(owner_notify.notify_once, keyed by lane and the oldest overdue job), through
the fleet's existing owner channel.

A read that fails is reported as a failed check, never as "nothing queued".
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

READ_SECS = 300
GH_TIMEOUT_SECS = 30
STATE_NAME = "linux-lane-queue-alarm.json"

Runner = Callable[..., subprocess.CompletedProcess]


def _state_dir() -> Path:
    return Path(os.environ.get("TARTCI_HOME") or Path.home() / ".tartci") / "state"


def _parse_time(value: object) -> Optional[float]:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def overdue_jobs(jobs: Iterable[dict], labels: list[str], now: float,
                 threshold: int) -> list[dict]:
    """Queued jobs that request exactly `labels` and are older than threshold.

    Label matching is case-insensitive, as GitHub's is. A job whose creation
    time is unreadable counts as overdue: it is queued and nobody can say for
    how long, which is what the alarm is for.
    """
    want = sorted(label.lower() for label in labels)
    out = []
    for job in jobs:
        if job.get("status") != "queued":
            continue
        if sorted(str(label).lower() for label in job.get("labels") or []) != want:
            continue
        created = _parse_time(job.get("created_at"))
        age = None if created is None else now - created
        if age is None or age >= threshold:
            out.append({"id": job.get("id"), "name": job.get("name"),
                        "run_id": job.get("run_id"), "age_seconds": age,
                        "html_url": job.get("html_url")})
    return sorted(out, key=lambda job: -(job["age_seconds"] or float("inf")))


def _gh_json(path: str, run: Runner) -> dict:
    gh = os.environ.get("TARTCI_GH_CLI", "ghapp")
    proc = run([gh, "api", path], capture_output=True, text=True,
               timeout=GH_TIMEOUT_SECS, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{gh} api {path} exited {proc.returncode}")
    return json.loads(proc.stdout)


def lane_overdue(lane: dict, now: float, run: Runner) -> list[dict]:
    """Overdue jobs of one lane. Raises when GitHub cannot be read."""
    repo, workflow = lane["repo"], lane["workflow"]
    jobs: list[dict] = []
    for status in ("queued", "in_progress"):
        runs = _gh_json(f"repos/{repo}/actions/runs?status={status}&per_page=50", run)
        for row in runs.get("workflow_runs") or []:
            if row.get("name") != workflow:
                continue
            page = _gh_json(f"repos/{repo}/actions/runs/{row['id']}/jobs?per_page=100", run)
            jobs.extend(page.get("jobs") or [])
    return overdue_jobs(jobs, lane["labels"], now, lane["queued_alarm_seconds"])


def _valid_lane(lane: object) -> bool:
    """The fields the alarm reads, shaped as validate_linux_lanes requires.

    The renderer (macos_fleet_lanes, 3.11+) is the authority; this runs under
    the watchdog's interpreter too, so it reads the table itself and skips a
    lane it cannot read rather than importing the renderer.
    """
    return (isinstance(lane, dict) and lane.get("enabled") is True
            and isinstance(lane.get("id"), str) and isinstance(lane.get("repo"), str)
            and isinstance(lane.get("workflow"), str)
            and isinstance(lane.get("labels"), list)
            and all(isinstance(label, str) for label in lane["labels"])
            and type(lane.get("queued_alarm_seconds")) is int)


def enabled_lanes(profiles: Optional[list] = None) -> list:
    """Every enabled [[linux_lane]] in the published fleet profiles.

    Needs tomllib (3.11+); the caller skips the check without it.
    """
    import tomllib  # noqa: PLC0415
    if profiles is None:
        import fleet_source  # noqa: PLC0415
        source = fleet_source.resolve(Path(__file__).resolve().parents[1])
        profiles = sorted(source.profiles_dir.glob(fleet_source.PROFILE_GLOB))
    lanes = []
    for path in profiles:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        host = (data.get("host") or {}).get("id", "")
        for lane in data.get("linux_lane") or []:
            if _valid_lane(lane):
                lanes.append(dict(lane, host=host))
    return lanes


def alert_pass(now: Optional[float] = None, *, lanes: Optional[list[dict]] = None,
               run: Runner = subprocess.run, notify=None,
               state_dir: Optional[Path] = None) -> dict:
    """One check. Returns {"skipped": reason} or {"overdue": {...}, "failed": {...}}."""
    import owner_notify  # noqa: PLC0415
    now = time.time() if now is None else now
    state_dir = state_dir or _state_dir()
    stamp = state_dir / STATE_NAME
    try:
        last = json.loads(stamp.read_text()).get("read_at", 0)
    except (OSError, ValueError, AttributeError):
        last = 0
    if isinstance(last, (int, float)) and 0 <= now - last < READ_SECS:
        return {"skipped": "read recently"}
    if lanes is None:
        try:
            import tomllib  # noqa: F401,PLC0415
        except ModuleNotFoundError:
            # The system python3 (3.9) cannot read profiles; the hosts whose
            # watchdog runs the pinned interpreter do this check.
            return {"skipped": "no tomllib"}
        lanes = enabled_lanes()
    if not lanes:
        return {"skipped": "no enabled Linux lane"}
    notify = notify or owner_notify.notify_once
    result: dict = {"overdue": {}, "failed": {}}
    for lane in lanes:
        key = f"{lane['host']}/{lane['id']}"
        try:
            overdue = lane_overdue(lane, now, run)
        except Exception as exc:  # noqa: BLE001 - one lane must not hide another
            result["failed"][key] = f"{type(exc).__name__}: {exc}"
            continue
        if not overdue:
            continue
        result["overdue"][key] = overdue
        oldest = overdue[0]
        minutes = "unknown" if oldest["age_seconds"] is None else int(oldest["age_seconds"] // 60)
        text = (f"[tartci] {lane['repo']} `{lane['workflow']}`: {len(overdue)} job(s) "
                f"queued for the {lane['host']} Linux lane {lane['id']} "
                f"(labels {','.join(lane['labels'])}); oldest {oldest['name']} "
                f"queued {minutes} min. Check the lane on {lane['host']} "
                f"(`tartci status`, the lane log, golden checks). {oldest.get('html_url') or ''}")
        result.setdefault("notified", {})[key] = notify(
            state_dir / f"linux-lane-queue-alarm-{lane['host']}-{lane['id']}.json",
            f"{key}:{oldest['id']}", text)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps({"read_at": now}))
    except OSError:
        pass
    return result


if __name__ == "__main__":
    print(json.dumps(alert_pass(), indent=2, default=str))

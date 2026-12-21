#!/usr/bin/env python3
"""Tell the owner when a job for a Linux fleet lane has been queued too long.

A [[linux_lane]] serves workflows from one repository. When the lane cannot
start a runner, its jobs stay queued and the required checks stay pending.

The launchd watchdog calls `alert_pass` on every pass, on every fleet host, so
a lane whose own host is down is still reported by its peers. At most every
READ_SECS this host lists each declared Linux lane's (enabled or not) queued
and in-progress runs of the lane's workflows and their jobs. A job still
`queued`, requesting exactly the lane's labels (case-insensitively):

  * while no job of the lane runs, past `queued_alarm_seconds`: "unserved";
  * while the lane is busy with others, past BACKLOG_MIN_SECS (8 h):
    "backlog" (an ordinary burst stays quiet).

The owner is told once per episode (owner_notify.notify_once, keyed by lane,
kind and the oldest overdue job), through the fleet's owner channel.

A read that fails, or a page that does not hold every run or job, is a failed
check, never "nothing queued". FAIL_PASSES failed passes in a row tell the
owner once per failure episode. Without tomllib the pass returns a WARN.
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
PAGE = 100
# Failed reads in a row (one per READ_SECS) before the owner is told.
FAIL_PASSES = 3
# A failure that alternates with good passes (one short read in an hour) never
# reaches FAIL_PASSES in a row, yet it leaves the check blind each time. This
# many failed passes inside the window tell the owner as well.
FAIL_WINDOW_SECS = 3600
# GitHub sometimes lists fewer runs than its own total_count; a second read
# normally agrees.
SHORT_READ_RETRIES = 2
SHORT_READ_PAUSE_SECS = 2
# Queued behind running jobs of the same lane: a burst, not an outage. With one
# supervisor a `tests` job holds the lane 30 to 45 minutes, so a wave of ten
# pushes (fleet-handbook had 38 open PRs on 2026-12-01) leaves the last one
# queued five to seven hours while the lane is healthy. The backlog alarm fires
# only past 8 h, a third of GitHub's 24 h queue limit, so it means "this will
# not drain before GitHub fails it", not "busy".
BACKLOG_FACTOR = 3
BACKLOG_MIN_SECS = 8 * 3600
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
    out = []
    for job in jobs:
        if job.get("status") != "queued":
            continue
        if not _labels_match(job, labels):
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


def _labels_match(job: dict, labels: list) -> bool:
    return sorted(str(label).lower() for label in job.get("labels") or []) == \
        sorted(label.lower() for label in labels)


def _read_complete(path: str, rows_key: str, run: Runner, sleep: Callable[[float], None]) -> list:
    """Every row GitHub counts for `path`, or RuntimeError.

    A page that came back full may hide more rows: that is a failed read. A
    short page (fewer rows than total_count, well under the page size) is
    GitHub disagreeing with itself, so it is read again before it is a failure.
    """
    for attempt in range(SHORT_READ_RETRIES + 1):
        page = _gh_json(path, run)
        rows = page.get(rows_key) or []
        total = int(page.get("total_count", len(rows)))
        if total <= len(rows):
            return rows
        if len(rows) >= PAGE:
            raise RuntimeError(f"{rows_key} {path}: total_count {total} exceeds one page of {PAGE}")
        if attempt < SHORT_READ_RETRIES:
            sleep(SHORT_READ_PAUSE_SECS)
    raise RuntimeError(f"short read: GitHub listed {len(rows)} of {total} {rows_key} for {path} "
                       f"after {SHORT_READ_RETRIES + 1} reads")


def _workflows(lane: dict) -> list[str]:
    return lane["workflows"] if "workflows" in lane else [lane.get("workflow")]


def lane_jobs(lane: dict, run: Runner, sleep: Callable[[float], None] = time.sleep) -> list:
    """Every job of the lane's workflows in queued or in-progress runs.

    Raises when GitHub cannot be read completely: rows missing against
    total_count are a failed read, never a shorter list.
    """
    repo, workflows = lane["repo"], _workflows(lane)
    jobs: list = []
    for status in ("queued", "in_progress"):
        rows = _read_complete(f"repos/{repo}/actions/runs?status={status}&per_page={PAGE}",
                              "workflow_runs", run, sleep)
        for row in rows:
            if row.get("name") not in workflows:
                continue
            jobs.extend(_read_complete(
                f"repos/{repo}/actions/runs/{row['id']}/jobs?per_page={PAGE}", "jobs", run, sleep))
    return jobs


def classify(jobs: list, lane: dict, now: float) -> dict:
    """{"unserved": [...], "backlog": [...]} of a lane's overdue jobs.

    unserved: queued past the lane's alarm while no job of the lane runs, so
    nothing is serving it (lane down, disabled, golden refused). backlog:
    queued while the lane is busy with other jobs; an ordinary burst, alarmed
    only past BACKLOG_FACTOR times the alarm, and at least BACKLOG_MIN_SECS.
    """
    labels = lane["labels"]
    running = any(job.get("status") == "in_progress" and _labels_match(job, labels)
                  for job in jobs)
    threshold = lane["queued_alarm_seconds"]
    if running:
        return {"unserved": [], "backlog": overdue_jobs(
            jobs, labels, now, max(BACKLOG_FACTOR * threshold, BACKLOG_MIN_SECS))}
    return {"unserved": overdue_jobs(jobs, labels, now, threshold), "backlog": []}


def _valid_lane(lane: object) -> bool:
    """The fields the alarm reads, shaped as validate_linux_lanes requires.

    The renderer (macos_fleet_lanes, 3.11+) is the authority; this runs under
    the watchdog's interpreter too, so it reads the table itself and skips a
    lane it cannot read rather than importing the renderer. A DISABLED lane is
    still read when no enabled lane serves the same label (alarmed_lanes).
    """
    return (isinstance(lane, dict) and type(lane.get("enabled")) is bool
            and isinstance(lane.get("id"), str) and isinstance(lane.get("repo"), str)
            and ("workflow" in lane) != ("workflows" in lane)
            and isinstance(_workflows(lane), list) and bool(_workflows(lane))
            and all(isinstance(name, str) and name.strip() for name in _workflows(lane))
            and isinstance(lane.get("labels"), list)
            and all(isinstance(label, str) for label in lane["labels"])
            and type(lane.get("queued_alarm_seconds")) is int)


def declared_lanes(profiles: Optional[list] = None) -> list:
    """Every [[linux_lane]], enabled or not, in the published fleet profiles.

    Needs tomllib (3.11+); the caller reports a WARN without it.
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


def _served_keys(lane: dict) -> set[tuple]:
    labels = tuple(sorted(label.lower() for label in lane["labels"]))
    return {(lane["repo"], workflow, labels) for workflow in _workflows(lane)}


def alarmed_lanes(lanes: list) -> list:
    """The declared lanes worth reading, one per label that has nobody serving it.

    A lane declared but disabled on one host (the second host's copy, waiting
    for its owner steps) is not a lane that is down when another host enabled
    for the same label serves it: that label is the enabled host's to alarm,
    and every other host's watchdog would otherwise page about a lane nobody
    expects to run. When no host serves a label, its disabled lanes are still
    read, because queued jobs for it are then truly unserved.
    """
    serving = {key for lane in lanes if lane["enabled"] for key in _served_keys(lane)}
    return [lane for lane in lanes if lane["enabled"] or _served_keys(lane) - serving]


def _read_stamp(stamp: Path) -> dict:
    try:
        value = json.loads(stamp.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _message(lane: dict, kind: str, jobs: list) -> str:
    oldest = jobs[0]
    minutes = "unknown" if oldest["age_seconds"] is None else int(oldest["age_seconds"] // 60)
    state = "enabled" if lane.get("enabled") else "DISABLED"
    why = ("no job of this lane is running, so nothing is serving it"
           if kind == "unserved" else "queued behind running jobs well past the alarm")
    workflows = " | ".join(_workflows(lane))
    return (f"[tartci] {lane['repo']} `{workflows}`: {len(jobs)} job(s) queued for "
            f"the {lane['host']} Linux lane {lane['id']} ({state}; labels "
            f"{','.join(lane['labels'])}); {why}. Oldest {oldest['name']} queued "
            f"{minutes} min. Check the lane on {lane['host']} (`tartci status`, the lane "
            f"log, golden checks). {oldest.get('html_url') or ''}")


def alert_pass(now: Optional[float] = None, *, lanes: Optional[list] = None,
               run: Runner = subprocess.run, notify=None,
               state_dir: Optional[Path] = None,
               sleep: Callable[[float], None] = time.sleep) -> dict:
    """One check.

    Returns {"skipped": reason}, {"warn": reason}, or {"overdue": {...},
    "failed": {...}, ...}. After FAIL_PASSES consecutive passes with a failed
    read, the owner is told once per failure episode.
    """
    import owner_notify  # noqa: PLC0415
    now = time.time() if now is None else now
    state_dir = state_dir or _state_dir()
    stamp = state_dir / STATE_NAME
    saved = _read_stamp(stamp)
    last = saved.get("read_at", 0)
    if isinstance(last, (int, float)) and 0 <= now - last < READ_SECS:
        return {"skipped": "read recently"}
    if lanes is None:
        try:
            import tomllib  # noqa: F401,PLC0415
        except ModuleNotFoundError:
            return {"warn": "this interpreter has no tomllib, so Linux lane queues "
                            "were NOT checked on this host"}
        lanes = declared_lanes()
    if not lanes:
        return {"skipped": "no Linux lane declared"}
    notify = notify or owner_notify.notify_once
    result: dict = {"overdue": {}, "failed": {}, "notify_failed": {}}

    def tell(state: Path, key: str, text: str, label: str) -> None:
        sent = notify(state, key, text)
        result.setdefault("notified", {})[label] = sent
        if isinstance(sent, dict) and not sent.get("sent") and not sent.get("skipped"):
            result["notify_failed"][label] = sent.get("detail", "")

    for lane in alarmed_lanes(lanes):
        key = f"{lane['host']}/{lane['id']}"
        try:
            found = classify(lane_jobs(lane, run, sleep), lane, now)
        except Exception as exc:  # noqa: BLE001 - one lane must not hide another
            result["failed"][key] = f"{type(exc).__name__}: {exc}"
            continue
        for kind in ("unserved", "backlog"):
            jobs = found[kind]
            if not jobs:
                continue
            result["overdue"][f"{key} {kind}"] = jobs
            tell(state_dir / f"linux-lane-queue-alarm-{lane['host']}-{lane['id']}-{kind}.json",
                 f"{key}:{kind}:{jobs[0]['id']}", _message(lane, kind, jobs), f"{key} {kind}")

    failures = int(saved.get("failures", 0) or 0)
    since = saved.get("failing_since")
    # One failure episode lasts until a whole window passes with no failed read;
    # its start is the dedup key, so the owner hears of it once however the
    # failures interleave with good passes.
    episode = saved.get("episode_start")
    if type(episode) not in (int, float):
        episode = None
    recent = [t for t in (saved.get("recent_failures") or [])
              if isinstance(t, (int, float)) and 0 <= now - t < FAIL_WINDOW_SECS]
    if not recent:
        # Nothing failed in a whole window, whatever ran in between (a host that
        # was off included): the old episode is over.
        episode = None
    if result["failed"]:
        failures += 1
        since = since or now
        recent.append(now)
        if failures >= FAIL_PASSES or len(recent) >= FAIL_PASSES:
            episode = episode or recent[0]
            detail = "; ".join(f"{k}: {v}" for k, v in sorted(result["failed"].items()))
            tell(state_dir / "linux-lane-queue-alarm-readfail.json", f"readfail:{episode}",
                 f"[tartci] Linux lane queue check is BLIND: reads have failed repeatedly "
                 f"since {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(episode))} "
                 f"({failures} in a row, {len(recent)} in the last "
                 f"{FAIL_WINDOW_SECS // 60} min), so a stuck lane would go unreported: "
                 f"{detail}"[:480], "readfail")
    else:
        failures, since = 0, None
        if not recent:
            episode = None
    result["consecutive_failures"] = failures
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps({"read_at": now, "failures": failures,
                                     "failing_since": since, "recent_failures": recent,
                                     "episode_start": episode}))
    except OSError:
        pass
    return result


if __name__ == "__main__":
    print(json.dumps(alert_pass(), indent=2, default=str))

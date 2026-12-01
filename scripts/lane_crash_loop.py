#!/usr/bin/env python3
"""A lane that restarts over and over without ever starting up, made visible.

2026-11-29: m3's vellum-gate-pr lane exited 1 about 1,800 times in 8 hours
(runner.sh died under `set -euo pipefail` on a missing events.jsonl) while
Vellum GPU proofs queued. 2026-09-13: 3,684 launches in 6 hours. Self-update
`verify` passed both times, and the watchdog's signatures all need a stale log.

Two readers share this module:

* self-update `verify` asks `startup_seen` whether each installed lane wrote a
  start-up event after the install (fleet_self_update.lane_start_problems).
* the launchd watchdog calls `alert_pass` every pass. A lane whose launchd
  `runs` count rose by more than N (TARTCI_LANE_CRASH_LOOP_RUNS, 10) within M
  minutes (TARTCI_LANE_CRASH_LOOP_MINUTES, 10) while the lane served no job
  (no `job_assigned` in its own events.jsonl over that span) is a crash loop.
  A start-up event does not count: a loop that logs `supervisor_start` and
  then dies in the claim, the scan or a later `set -e` path must still flag. It writes a `lane_crash_loop`
  event (lane, runs delta, last exit code) to the lane's events.jsonl and the
  host's lane-crash-loop log, and opens one issue per episode through
  host_off's path. REPORT ONLY: it never stops or quarantines a lane.

Healthy lanes restart at most once per 10 minutes and twice per 30 (m3 and
m5s, 7 days of events), so N=10 is five times the worst healthy window. TARTCI_LANE_CRASH_LOOP=0
turns the watchdog signature off.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import plistlib
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import host_off

#: What runner.sh writes when a supervisor starts, or while it waits to take
#: over a lane from a live incumbent (a lane that is alive and waiting).
STARTUP_EVENTS = ("supervisor_start", "supervisor_handoff_wait", "supervisor_handoff_done")
DEFAULT_RUNS = 10
DEFAULT_MINUTES = 10
#: Samples older than this are dropped; a baseline needs one pass of slack.
SLACK_SECONDS = 150
TAIL_BYTES = 512 * 1024
LABEL_PREFIX = "com.danielraffel.tartci."
#: The event runner.sh writes when a job is actually assigned to the lane.
JOB_EVENTS = ("job_assigned",)


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(text: Any) -> float | None:
    try:
        return dt.datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def events_since(path: str | os.PathLike, since: float,
                 names: tuple[str, ...] = STARTUP_EVENTS) -> int:
    """Events named `names` in the tail of `path` stamped at or after `since`.

    An unreadable or missing log counts none: a lane that cannot write its
    event log has not started up or served. Event stamps have one-second resolution, so
    `since` is floored to the second.
    """
    floor = int(since)
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TAIL_BYTES))
            data = handle.read().decode("utf-8", "replace")
    except OSError:
        return 0
    count = 0
    for line in data.splitlines():
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("event") not in names:
            continue
        stamp = _epoch(row.get("ts"))
        if stamp is not None and stamp >= floor:
            count += 1
    return count


def startup_events_since(path: str | os.PathLike, since: float) -> int:
    return events_since(path, since, STARTUP_EVENTS)


def jobs_since(path: str | os.PathLike, since: float) -> int:
    return events_since(path, since, JOB_EVENTS)


def startup_seen(path: str | os.PathLike, since: float) -> bool:
    return startup_events_since(path, since) > 0


def parse_print(text: str) -> dict[str, Any]:
    """`runs` and the last exit code from `launchctl print` (None when absent)."""
    runs = None
    last_exit = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("runs = ") and runs is None:
            try:
                runs = int(line[len("runs = "):].strip())
            except ValueError:
                pass
        elif line.startswith("last exit code = "):
            last_exit = line[len("last exit code = "):].strip()
    return {"runs": runs, "last_exit_code": last_exit}


def _launchctl_print(label: str) -> str | None:
    try:
        proc = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                              capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def discover_lanes(launch_agents_dir: str) -> list[dict[str, str]]:
    """Each tartci lane LaunchAgent: label and its events.jsonl.

    A lane is a plist that names TARTCI_EVENT_LOG and is not an interval job
    (an interval agent is started over and over by design).
    """
    lanes = []
    for path in sorted(Path(launch_agents_dir).glob("*.plist")):
        try:
            value = plistlib.loads(path.read_bytes())
        except Exception:  # noqa: BLE001 - an unreadable plist is not a lane
            continue
        label = str(value.get("Label") or "")
        env = value.get("EnvironmentVariables") or {}
        if not label.startswith(LABEL_PREFIX) or value.get("StartInterval") \
                or value.get("StartCalendarInterval"):
            continue
        log = env.get("TARTCI_EVENT_LOG") if isinstance(env, dict) else None
        if log:
            lanes.append({"label": label, "event_log": str(log)})
    return lanes


def detect(lanes: list[dict[str, str]], samples: dict[str, list[list[float]]], now: float, *,
           max_runs: int, window_s: float,
           reader: Callable[[str], str | None] = _launchctl_print
           ) -> tuple[list[dict[str, Any]], dict[str, list[list[float]]]]:
    """(crash-looping lanes, samples to keep). Pure but for `reader` and the logs."""
    found: list[dict[str, Any]] = []
    kept: dict[str, list[list[float]]] = {}
    for lane in lanes:
        label = lane["label"]
        text = reader(label)
        if text is None:
            continue  # not loaded: the watchdog's own checks report that
        reading = parse_print(text)
        runs = reading["runs"]
        if runs is None:
            continue
        history = [s for s in samples.get(label, []) if now - s[0] <= window_s + SLACK_SECONDS]
        if history and runs < history[-1][1]:
            history = []  # booted out and back in: the counter restarted
        if history:
            base_ts, base_runs = history[0]
            delta = runs - int(base_runs)
            if delta > max_runs and jobs_since(lane["event_log"], base_ts) == 0:
                found.append({"lane": label, "runs_delta": delta,
                              "window_s": int(now - base_ts), "runs": runs,
                              "last_exit_code": reading["last_exit_code"],
                              "event_log": lane["event_log"]})
        kept[label] = [*history, [now, runs]]
    return found, kept


def alert_text(found: list[dict[str, Any]], host: str, since: str) -> tuple[str, str]:
    title = f"[tartci] {host}: lane crash loop since {since}"
    lines = [f"On {host}, {len(found)} lane(s) restarted repeatedly while serving no job, "
             "so they serve nothing while jobs may queue. Report only: nothing was "
             f"stopped. Run: ssh {host} 'tartci pool status'", ""]
    for item in found:
        lines.append(f"- `{item['lane']}`: {item['runs_delta']} launches in "
                     f"{item['window_s'] // 60} min, last exit code {item['last_exit_code']}. "
                     f"Read its stderr log and `{item['event_log']}` (a lane that cannot write "
                     "its events.jsonl dies at start under `set -euo pipefail`).")
    lines += ["", "Verify: the lane writes `job_assigned` to its events.jsonl. This issue "
              "closes itself when no lane on the host is looping."]
    return title, "\n".join(lines)


def _scratch(directory: Path) -> bool:
    scratch = os.path.realpath(tempfile.gettempdir())
    return os.path.realpath(str(directory)).startswith(scratch + os.sep)


def _append_lane_event(found: dict[str, Any], now: float) -> None:
    row = {"ts": _iso(now), "event": "lane_crash_loop", "runner": found["lane"], "vm": "",
           "detail": (f"{found['runs_delta']} launches in {found['window_s'] // 60} min while "
                      f"serving no job; last exit code {found['last_exit_code']}"),
           "fields": {"runs_delta": found["runs_delta"], "window_s": found["window_s"],
                      "last_exit_code": found["last_exit_code"]}}
    try:
        with open(found["event_log"], "a") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass  # the lane may be dying for want of this very file


def alert_pass(now: float | None = None, *, launch_agents_dir: str | None = None,
               state_root: Path | None = None, save: bool = True,
               reader: Callable[[str], str | None] = _launchctl_print,
               issue: Any = None, close: Any = None, host: str | None = None) -> dict[str, Any]:
    """The watchdog's pass. Never stops a lane; never raises on a bad read."""
    now = time.time() if now is None else now
    if os.environ.get("TARTCI_LANE_CRASH_LOOP", "1") == "0":
        return {"found": [], "disabled": True}
    max_runs = int(os.environ.get("TARTCI_LANE_CRASH_LOOP_RUNS", DEFAULT_RUNS))
    window_s = float(os.environ.get("TARTCI_LANE_CRASH_LOOP_MINUTES", DEFAULT_MINUTES)) * 60
    state_root = state_root or Path.home() / ".tartci" / "state"
    launch_agents_dir = launch_agents_dir or str(Path.home() / "Library" / "LaunchAgents")
    host = host or os.uname().nodename.split(".")[0]
    directory = state_root / "lane-crash-loop"
    samples_path = directory / "samples.json"
    state_path = directory / "alert.json"
    prior = host_off._read_json(samples_path) or {}
    samples = {k: v for k, v in prior.items() if isinstance(v, list)}
    found, kept = detect(discover_lanes(launch_agents_dir), samples, now,
                         max_runs=max_runs, window_s=window_s, reader=reader)
    if not save:
        return {"found": found}
    directory.mkdir(parents=True, exist_ok=True)
    samples_path.write_text(json.dumps(kept))
    before = host_off._read_json(state_path) or {}
    since = str(before.get("since") or (_iso(now) if found else "")) or None

    def raise_event() -> None:
        for item in found:
            _append_lane_event(item, now)
        host_off.event(directory, "lane_crash_loop", f"{host}: {len(found)} lane(s)",
                       {"lanes": [{k: i[k] for k in ("lane", "runs_delta", "last_exit_code")}
                                  for i in found]}, now)

    switched_on = os.environ.get("TARTCI_LANE_CRASH_LOOP_ISSUE", "1") != "0"
    out = host_off.episode_alert(
        state_path, active=bool(found), resolved=not found, since=since,
        raise_event=raise_event, render=lambda: alert_text(found, host, since or ""),
        issue=issue, close=close,
        issues_enabled=switched_on and (issue is not None or not _scratch(state_root)))
    return {"found": found, **out}

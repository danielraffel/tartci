#!/usr/bin/env python3
"""Tell the lead when a job is close to this host's own limit, or ended by it.

runner.sh stops a job after the lane's limit (`job_timeout_seconds`, two hours
by default). GitHub then reports that the runner "lost communication with the
server", which looks like a network fault: on 2026-12-29 a release proof was
lost that way after two hours. The runner writes `job_warn` at three quarters
of the limit, and until now nothing read it.

The launchd watchdog calls `alert_pass` on every pass. It reads the recent end
of each lane's events.jsonl and sends one message for each `job_warn` and each
`job_timeout` through lead_relay. A message that could not be sent is tried
again on later passes while the event is younger than LOOKBACK_SECONDS.

It only reads and reports. Receipts live in `~/.tartci/state/job-limit-alarm/`.

Python 3.9-safe: the launchd python on fleet hosts is /usr/bin/python3.
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import lane_crash_loop
import lead_relay
import serving_truth_alarm

EVENTS = ("job_warn", "job_timeout")
LOOKBACK_SECONDS = 60 * 60
#: A failed send is tried again after this long.
RETRY_SECONDS = 5 * 60
RECEIPT_KEEP_SECONDS = 24 * 60 * 60

Sender = Callable[[Sequence[str], str], Tuple[int, str]]


def state_dir() -> pathlib.Path:
    root = os.environ.get("TARTCI_HOME") or str(pathlib.Path.home() / ".tartci")
    return pathlib.Path(root) / "state" / "job-limit-alarm"


def describe(host: str, lane: str, row: Dict[str, Any]) -> str:
    fields = row.get("fields") if isinstance(row.get("fields"), dict) else {}
    limit, elapsed = fields.get("limit_s"), fields.get("elapsed_s")
    if fields.get("run_id") and fields.get("job_id"):
        job = (f"https://github.com/{fields.get('repo')}/actions/runs/{fields['run_id']}"
               f"/job/{fields['job_id']}")
    else:
        job = f"a job of {fields.get('repo') or 'an unknown repository'} (its number is not known)"
    if row["event"] == "job_timeout":
        return (f"[tartci] {host}: our own limit of {int(limit) // 60} min stopped {job} on lane "
                f"{lane}. GitHub may report a lost runner; the network was not the cause. "
                "The limit is the lane's job_timeout_seconds.")
    end = time.strftime("%H:%MZ", time.gmtime(
        lane_crash_loop._epoch(row.get("ts")) + int(limit) - int(elapsed)))
    return (f"[tartci] {host}: {job} on lane {lane} has run {int(elapsed) // 60} min. Our own "
            f"limit of {int(limit) // 60} min stops it at {end}.")


def alert_pass(launch_agents_dir: str, now: Optional[float] = None,
               directory: Optional[pathlib.Path] = None, host: Optional[str] = None,
               send: Optional[Sender] = None) -> Dict[str, List[Any]]:
    """`told`: messages sent now. `failed`: (message, reason) not sent."""
    now = time.time() if now is None else now
    directory = directory or state_dir()
    host = host or os.uname().nodename.split(".")[0]
    out: Dict[str, List[Any]] = {"told": [], "failed": []}
    for lane in lane_crash_loop.discover_lanes(launch_agents_dir):
        rows = serving_truth_alarm.read_event_paths(
            [pathlib.Path(lane["event_log"])], now - LOOKBACK_SECONDS)
        for row in rows:
            fields = row.get("fields")
            # Without a stamp or a limit the row is from an older runner.sh.
            if row.get("event") not in EVENTS or not isinstance(fields, dict) \
                    or type(fields.get("limit_s")) is not int \
                    or type(fields.get("elapsed_s")) is not int \
                    or lane_crash_loop._epoch(row.get("ts")) is None:
                continue
            text = describe(host, lane["label"], row)
            key = f"{lane['label']}:{row.get('vm')}:{row['event']}:{row['ts']}"
            receipt = directory / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".json")
            if '"sent_at"' in _text(receipt):
                continue
            result = lead_relay.page(receipt, host, key, text, now=now, send=send,
                                     repeat_seconds=RETRY_SECONDS)
            if result.get("sent"):
                out["told"].append(text)
            elif result.get("skipped") == "disabled":
                out["failed"].append((text, "no lead relay configured"))
            elif result.get("skipped") == "send failed":
                out["failed"].append((text, result.get("detail") or "send failed"))
    _forget_old_receipts(directory, now)
    return out


def _text(path: pathlib.Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def _forget_old_receipts(directory: pathlib.Path, now: float) -> None:
    for path in directory.glob("*.json*") if directory.is_dir() else []:
        try:
            if now - path.stat().st_mtime > RECEIPT_KEEP_SECONDS:
                path.unlink()
        except OSError:
            continue

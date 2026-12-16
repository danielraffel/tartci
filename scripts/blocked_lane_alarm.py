#!/usr/bin/env python3
"""Page the lead when a lane on this host has been blocked for 30 minutes.

`tartci pool status` lists each lane that takes queued work and serves none
(`fleet.serving.blocked_lanes`, with `blocked_seconds`). Nobody reads it on a
schedule: on 2026-12-15 two lanes sat blocked on disk for about four hours
behind a WARNING line. The launchd watchdog calls `alert_pass` on every pass.
It reads this generation's `tartci pool status --json` (the same reader as
pool_log.py) and, for every lane blocked longer than ALARM_SECONDS, pages the
lead through lead_relay, at most once per lane every REPEAT_SECONDS while the
lane stays blocked. A lane that serves again gets one "cleared" message and
its receipt is removed.

A status that cannot be read is reported as a failed check (`error`), never
as "nothing blocked". Receipts live in `~/.tartci/state/blocked-lane-alarm/`.

Python 3.9-safe: the launchd python on fleet hosts is /usr/bin/python3.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import lead_relay
import pool_log

ALARM_SECONDS = 30 * 60
REPEAT_SECONDS = 30 * 60
ALARM_CLASS = "lane_blocked"

Runner = Callable[[Sequence[str], float], Tuple[int, str, str]]
Sender = Callable[[Sequence[str], str], Tuple[int, str]]


def state_dir() -> pathlib.Path:
    root = os.environ.get("TARTCI_HOME") or str(pathlib.Path.home() / ".tartci")
    return pathlib.Path(root) / "state" / "blocked-lane-alarm"


def _receipt(directory: pathlib.Path, label: str) -> pathlib.Path:
    return directory / (re.sub(r"[^A-Za-z0-9_.-]", "_", label) + ".json")


def read_status(runner: Runner) -> Dict[str, Any]:
    """The full `pool status --json` object, or `{"error": ...}`."""
    try:
        argv = pool_log.status_argv()
    except ValueError as error:
        return {"error": str(error)}
    code, out, err = runner(argv, pool_log.STATUS_TIMEOUT_S)
    if code != 0:
        first = (err.strip() or out.strip() or f"exit {code}").splitlines()[0]
        return {"error": f"pool status exited {code}: {first[:300]}"}
    try:
        value = json.loads(out)
    except ValueError as error:
        return {"error": f"pool status printed no JSON: {error}"}
    if not isinstance(value, dict):
        return {"error": "pool status printed JSON that is not an object"}
    return value


def overdue_lanes(status: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """Lanes blocked longer than ALARM_SECONDS; None when serving was not measured."""
    fleet = status.get("fleet") if isinstance(status.get("fleet"), dict) else {}
    serving = fleet.get("serving") if isinstance(fleet.get("serving"), dict) else {}
    if not fleet.get("managed") or serving.get("blocked") is None:
        return None
    lanes = []
    for lane in serving.get("blocked_lanes") or []:
        if not isinstance(lane, dict) or not lane.get("label"):
            continue
        try:
            seconds = int(lane.get("blocked_seconds") or 0)
        except (TypeError, ValueError):
            continue
        if seconds > ALARM_SECONDS:
            lanes.append(lane)
    return lanes


def describe(host: str, lane: Dict[str, Any]) -> str:
    cause = lane.get("cause") or "unserved"
    text = (f"[tartci] {host}: lane {lane['label']} has been blocked "
            f"{int(lane['blocked_seconds']) // 60} min (cause={cause}")
    if lane.get("reason"):
        text += f", reason={lane['reason']}"
    if lane.get("volume_path"):
        text += f", volume={lane['volume_path']}"
    text += "). It takes queued work and serves none. Check `tartci pool status` on the host."
    return text


def alert_pass(now: Optional[float] = None, runner: Runner = pool_log.run,
               directory: Optional[pathlib.Path] = None,
               send: Optional[Sender] = None) -> Dict[str, Any]:
    """Page for overdue lanes and clear the ones that recovered. Never raises
    for an unreadable status; returns what it did."""
    now = time.time() if now is None else now
    directory = directory or state_dir()
    status = read_status(runner)
    if "error" in status:
        return {"error": status["error"]}
    lanes = overdue_lanes(status)
    if lanes is None:
        return {"skipped": "serving not measured on this host"}
    host = str(status.get("host") or "this host")
    out: Dict[str, Any] = {"overdue": {}, "paged": [], "cleared": [], "failed": {}}
    open_labels = set()
    for lane in lanes:
        label = str(lane["label"])
        open_labels.add(label)
        out["overdue"][label] = int(lane["blocked_seconds"])
        result = lead_relay.page(_receipt(directory, label), host, f"{ALARM_CLASS}:{label}",
                                 describe(host, lane), now=now, send=send,
                                 repeat_seconds=REPEAT_SECONDS)
        if result.get("sent"):
            out["paged"].append(label)
        elif result.get("skipped") == "send failed":
            out["failed"][label] = result.get("detail") or "send failed"
        elif result.get("skipped") == "disabled":
            # No relay command on this host: say so on every pass, never quietly.
            out["failed"][label] = "no lead relay configured (TARTCI_LEAD_RELAY_COMMAND / [host] lead_relay_command)"
    for receipt in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            key = str(json.loads(receipt.read_text()).get("key") or "")
        except (OSError, ValueError, AttributeError):
            continue
        prefix = f"{host}:{ALARM_CLASS}:"
        if not key.startswith(prefix):
            continue
        label = key[len(prefix):]
        if label in open_labels:
            continue
        result = lead_relay.clear(receipt, host, f"{ALARM_CLASS}:{label}",
                                  f"[tartci] {host}: lane {label} is no longer blocked.",
                                  send=send)
        if result.get("sent"):
            out["cleared"].append(label)
    return out


if __name__ == "__main__":
    print(json.dumps(alert_pass(), indent=2, sort_keys=True))

#!/usr/bin/env python3
"""Report queued lanes that had capacity but no admitted VM.

The audit is read-only.  It accepts replay data so the admission decision in
the lane event log can be tested without contacting hosts or GitHub.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from typing import Any

UTC = dt.timezone.utc
QUEUED_MIN = 15.0
HOST_VM_CAP = 2
LEASE_STALE_S = 180
INCIDENT_MIN = 60.0
INCIDENTS = {"teardown_incomplete", "delete_unproved", "teardown_pending_delete"}
ADMISSIONS = {"job_assigned", "admission_parallel_start"}
LABELS = re.compile(r"labels=([^\s]+)")
KEY_VALUES = re.compile(r"([a-z_]+)=([^\s]+)")


def T(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _json(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def admission_reason(event: dict[str, Any]) -> str | None:
    """Return the typed reason from an admission event, if present."""
    fields = event.get("fields") if isinstance(event.get("fields"), dict) else {}
    candidates = [fields, event.get("admission"), event.get("admission_json"), event.get("detail")]
    for candidate in candidates:
        data = _json(candidate)
        if data:
            for key in ("reason", "denial_reason", "admission_reason"):
                if isinstance(data.get(key), str) and data[key].strip():
                    return data[key].strip()
        if isinstance(candidate, str):
            match = re.search(r"(?:^|\s)(?:reason|denial_reason|admission_reason)=([^\s]+)", candidate)
            if match:
                return match.group(1)
    return None


def _labels(event: dict[str, Any]) -> set[str]:
    detail = str(event.get("detail", ""))
    match = LABELS.search(detail)
    return {part.lower() for part in match.group(1).split(",")} if match else set()


def lane_state(events: list[dict[str, Any]], now: dt.datetime) -> dict[str, Any]:
    labels: set[str] = set()
    live: set[str] = set()
    incidents: list[dict[str, Any]] = []
    admits: list[dt.datetime] = []
    last_decision: tuple[dt.datetime, str] | None = None
    for event in events:
        try:
            stamp = T(event["ts"])
        except (KeyError, TypeError, ValueError):
            continue
        name = str(event.get("event", ""))
        labels |= _labels(event)
        if name in ADMISSIONS:
            admits.append(stamp)
        reason = admission_reason(event)
        if reason:
            last_decision = (stamp, reason)
        vm = str(event.get("vm", ""))
        # An incident event names the VM it could not tear down; that VM is not
        # a live one, so it must not hide the incident behind the live-VM gate.
        if vm and name not in INCIDENTS and (now - stamp).total_seconds() <= 6 * 3600:
            if name == "teardown":
                live.discard(vm)
            else:
                live.add(vm)
        if name in INCIDENTS and (now - stamp).total_seconds() <= INCIDENT_MIN * 60:
            incidents.append({"ts": stamp, "event": name, "vm": vm})
    return {"labels": labels, "live_vms": sorted(live), "incidents": incidents,
            "admits": admits, "last_decision": last_decision}


def queued_jobs(repo_data: dict[str, Any], now: dt.datetime) -> list[dict[str, Any]]:
    jobs = []
    for run, rows in (repo_data.get("jobs") or {}).items():
        for job in rows:
            if job.get("status") != "queued":
                continue
            try:
                age = (now - T(job["created_at"])).total_seconds() / 60
            except (KeyError, TypeError, ValueError):
                continue
            jobs.append({"run": run, "age": age,
                         "labels": {str(x).lower() for x in job.get("labels", [])}})
    return jobs


def host_capacity(info: dict[str, Any] | None, now: dt.datetime) -> dict[str, int] | None:
    if not isinstance(info, dict) or not isinstance(info.get("leases"), list):
        return None
    pids = {int(pid) for pid in info.get("pids", []) if str(pid).isdigit()}
    if not all(isinstance(lease, dict) for lease in info["leases"]):
        return None
    live = stale = 0
    for lease in info["leases"]:
        if lease.get("command_kind") != "tart-macos-vm":
            continue
        try:
            fresh = (now - T(lease["heartbeat_at"])).total_seconds() <= LEASE_STALE_S
        except (KeyError, TypeError, ValueError):
            fresh = False
        if fresh and lease.get("pid") in pids:
            live += 1
        else:
            stale += 1
    return {"live": live, "stale": stale}


def _decision(state: dict[str, Any]) -> str:
    decision = state.get("last_decision")
    if not decision:
        return "admission_reason=unknown"
    stamp, reason = decision
    return f"admission_reason={reason}@{stamp.strftime('%H:%M:%SZ')}"


def audit(hosts: dict[str, Any], repos: dict[str, Any], now: dt.datetime,
          host_leases: dict[str, Any] | None = None) -> tuple[list[str], list[str], dict[str, int]]:
    host_leases = host_leases or {}
    findings: list[str] = []
    unknown: list[str] = []
    control = {"hosts": 0, "lanes": 0, "repos": 0, "jobs_scanned": 0}
    queues: dict[str, list[dict[str, Any]]] = {}
    for repo, data in repos.items():
        if not isinstance(data, dict):
            unknown.append(f"UNKNOWN repo={repo} reason={data or 'unreadable'}")
            continue
        control["repos"] += 1
        control["jobs_scanned"] += sum(len(rows) for rows in (data.get("jobs") or {}).values())
        queues[repo] = queued_jobs(data, now)
    for host, lanes in hosts.items():
        if not isinstance(lanes, dict):
            unknown.append(f"UNKNOWN host={host} reason={lanes or 'unreadable'}")
            continue
        control["hosts"] += 1
        for lane, events in lanes.items():
            if not events:
                unknown.append(f"UNKNOWN host={host} lane={lane} reason=no events read")
                continue
            control["lanes"] += 1
            state = lane_state(events, now)
            capacity = host_capacity(host_leases.get(host), now)
            for incident in state["incidents"]:
                admitted = any(stamp > incident["ts"] for stamp in state["admits"])
                findings.append(f"LANE-INCIDENT host={host} lane={lane} last_incident={incident['event']} "
                                f"admitted_since_incident={'yes' if admitted else 'no'}")
            if capacity is None:
                # Unreadable capacity does not show the lane had room, so it is
                # reported as unknown rather than as a queued-idle finding.
                unknown.append(f"UNKNOWN host={host} lane={lane} reason=host capacity unreadable")
                continue
            reason = (None if capacity["live"] >= HOST_VM_CAP else
                      f"stale_hold={capacity['stale']}" if capacity["stale"] else
                      f"free_slot={HOST_VM_CAP - capacity['live']}")
            if state["live_vms"] or reason is None:
                continue
            matching = [(repo, job) for repo, jobs in queues.items()
                        for job in jobs if job["age"] > QUEUED_MIN and state["labels"] and job["labels"] <= state["labels"]]
            for repo, job in matching:
                findings.append(
                    f"QUEUED-IDLE host={host} lane={lane} repo={repo} oldest_queued={job['age']:.0f}m "
                    f"live_vms=0 {reason} {_decision(state)}")
    return findings, unknown, control


def render(findings: list[str], unknown: list[str], control: dict[str, int], now: dt.datetime) -> str:
    lines = findings + unknown
    prefix = "CLEAN" if not lines else "CONTROL"
    lines.append(f"{prefix} lane_stall_audit {now.strftime('%Y-%m-%dT%H:%M:%SZ')}: "
                 f"hosts_read={control['hosts']} lanes_checked={control['lanes']} "
                 f"repos_read={control['repos']} jobs_scanned={control['jobs_scanned']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--replay", required=True)
    args = parser.parse_args(argv)
    fixture = json.load(open(args.replay, encoding="utf-8"))
    now = T(fixture["now"])
    findings, unknown, control = audit(fixture["hosts"], fixture["repos"], now, fixture.get("host_leases"))
    print(render(findings, unknown, control, now))
    return 1 if findings else 3 if unknown else 0


if __name__ == "__main__":
    raise SystemExit(main())

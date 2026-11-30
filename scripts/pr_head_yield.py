#!/usr/bin/env python3
"""Hold back a new PR-head VM while another repository's merge group waits.

A running VM is never pre-empted, so on a host whose gate reserve fits two
Pulp VMs and nothing else (m5studio: 20 cores, two 8-core Pulp gate VMs) a
queued Vellum merge-group job cannot start while Pulp keeps both slots busy
with PR-head proofs. Slot priority ranks merge_group ahead of pull_request,
but only for a free slot the merge-group lane can use right then.

A lane slot opted in with `[[lane]] yield_pr_head_to` asks, before it starts
a VM for its PR-head tier:

  * does the named repository have queued merge_group demand on this host?
    Read from the slot-demand detail files that repository's own lanes' scans
    wrote (scripts/slot_demand.py). No GitHub call.
  * does this lane's own repository have queued merge_group or release demand?
    Read from this lane's own detail files.

It yields only when the answers are yes and no. Demand on both sides, no
demand there, or no fresh detail file for the other repository (unknown)
claims as before: the rule never blocks on what it cannot read. It never
touches a merge_group or release claim.

CLI:
  pr_head_yield.py decide --own-dir DIR --repo OWNER/REPO --other-dir DIR...
prints `yield repo=... demand=N ...` or `claim reason=...`. Exit 0 always.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slot_demand  # noqa: E402

DEFAULT_MAX_AGE_SECS = 600
MERGE_GROUP = slot_demand.MERGE_GROUP


def _tier_key(path: str) -> str:
    """The tier key a detail file was written for (`<runner>.slot-demand.<key>.json`)."""
    name = os.path.basename(path)
    marker = ".slot-demand."
    if marker not in name or not name.endswith(".json"):
        return ""
    return name.split(marker, 1)[1][: -len(".json")]


def _fresh(paths: List[str], max_age: int) -> List[Tuple[str, Dict[str, Any]]]:
    out = []
    for path in sorted(paths):
        detail = slot_demand.read_detail(path, max_age)
        if detail is not None:
            out.append((path, detail))
    return out


def _count(detail: Dict[str, Any], cls: Optional[str] = None) -> int:
    total = 0
    for name, row in (detail.get("classes") or {}).items():
        if not isinstance(row, dict):
            continue
        if cls is not None and name != cls:
            continue
        try:
            total += max(0, int(row.get("count") or 0))
        except (TypeError, ValueError):
            continue
    return total


def detail_files(directory: str) -> List[str]:
    return glob.glob(os.path.join(glob.escape(directory), "*.slot-demand.*.json"))


def own_demand(own: List[Tuple[str, Dict[str, Any]]]) -> str:
    """`merge_group`, `release` or "" for this lane's own fresh detail files.

    A tier whose label names a release (pulp-release-tagged,
    pulp-release-pr-gate) is release demand whatever its run's event.
    """
    for path, detail in own:
        if _count(detail, MERGE_GROUP) > 0:
            return "merge_group"
    for path, detail in own:
        if "release" in _tier_key(path) and _count(detail) > 0:
            return "release"
    return ""


def decide(own_dir: str, other_dirs: List[str], max_age: int) -> str:
    own = _fresh(detail_files(own_dir), max_age) if own_dir else []
    mine = own_demand(own)
    if mine:
        return f"claim reason=own_{mine}_demand"
    other_paths: List[str] = []
    for directory in other_dirs:
        other_paths.extend(detail_files(directory))
    other = _fresh(other_paths, max_age)
    if not other:
        return "claim reason=other_demand_unknown"
    demand = sum(_count(detail, MERGE_GROUP) for _, detail in other)
    if demand <= 0:
        return "claim reason=no_other_merge_group_demand"
    oldest = ""
    for _, detail in other:
        row = (detail.get("classes") or {}).get(MERGE_GROUP) or {}
        stamp = row.get("oldest_created_at") if isinstance(row, dict) else None
        if isinstance(stamp, str) and stamp and (not oldest or stamp < oldest):
            oldest = stamp
    return f"yield demand={demand} oldest={oldest or 'unknown'} files={len(other)}"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="pr_head_yield")
    sub = parser.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("decide")
    d.add_argument("--own-dir", default="")
    d.add_argument("--other-dir", action="append", default=[])
    d.add_argument("--repo", required=True)
    d.add_argument("--max-age-secs", type=int, default=DEFAULT_MAX_AGE_SECS)
    args = parser.parse_args(argv)
    try:
        line = decide(args.own_dir, args.other_dir, args.max_age_secs)
    except Exception as error:  # noqa: BLE001 - never block on a helper fault
        line = f"claim reason=helper_failed:{type(error).__name__}"
    if line.startswith("yield "):
        line = f"yield repo={args.repo} " + line[len("yield "):]
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

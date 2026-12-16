"""Urgent deploys: reviewed entries that let a fix skip self-update's heavy-queue wait.

A host defers its update drain while its gate queue is heavy, for up to
`queue_heavy_max_defer_seconds` (3 h), and hosts take their turns one at a
time. On a day the queue never goes light, a merged fix reaches the last host
several hours after it lands, and a fix for the backlog itself waits out the
backlog it would relieve (2026-12-16: three fixes sat undeployed for 2 h or
more behind 18 to 34 queued gate jobs).

`fleet/urgent-deploys.json` lists the changes that should not wait:

    {"schema": "tartci.urgent-deploys/v1",
     "entries": [{"commit": "<40-hex merge commit on main>", "pr": 1935,
                  "reason": "...", "expires": "2026-12-18T00:00:00Z"}]}

An entry names its change in one of three ways:

- `commit`: a full first-parent commit of main (a merge commit). `pr` may
  ride along and must then agree with the commit's subject
  ("Merge pull request #N from ..."), or the entry is ignored.
- `pr` alone: resolved to the first-parent commit in the update's range whose
  subject is "Merge pull request #N from ...".
- `tart`: a Tart version. It applies while this turn upgrades Tart to that
  version from the pin in `fleet/tart.toml`, so a Tart bump can be rolled out
  the same way.

Every entry needs a non-empty `reason` and an `expires` time (ISO 8601, UTC).
An expired entry, an entry expiring more than MAX_LIFETIME_SECONDS from now,
a malformed entry and a commit the target's history does not contain are
ignored, each with a note in the receipt.

When the update a host is about to take (installed..target, first parent)
contains a listed commit, or its Tart turn moves to a listed version, the
host does not wait for a light queue: it drains at its next pass, and once the
host updating ahead of it finishes, it takes the next turn instead of stepping
aside. Nothing else changes. The target is still the newest soaked commit with
green checks on main, so a listed commit that is still soaking or is red is not
in the range and is not urgent. The drain still waits for in-flight jobs, the
target is still validated and installed, a failure still rolls back, the
announce protocol still lets only one host update at a time, and a host takes
at most one urgent drain per heavy-queue window (fleet_self_update).

Why reading the manifest from the target is safe. Self-update reads the file
from the target generation's checkout, as deploy_class classifies a range from
the target's own copy. An entry reaches main only through a reviewed PR, so it
is not self-certified the way a commit trailer would be. A merge commit's sha
does not exist until it merges, and self-update ignores an entry whose commit
itself changes the manifest (a PR naming its own number), so an entry is always
a later reviewed PR. That PR must itself soak and pass checks before any host
reads it from a target, and a host must already run a generation that knows
the manifest. Urgency only moves the drain earlier: every check that decides
whether the target is safe to install still runs.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

MANIFEST = Path("fleet") / "urgent-deploys.json"
SCHEMA = "tartci.urgent-deploys/v1"
# An entry may be live for at most this long, so a reviewed entry cannot make
# a change urgent indefinitely.
MAX_LIFETIME_SECONDS = 7 * 86400
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_VERSION = re.compile(r"\d+\.\d+\.\d+")
_MERGE_SUBJECT = re.compile(r"^Merge pull request #(\d+) from ")


def _epoch(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return parsed.replace(tzinfo=dt.timezone.utc).timestamp()


def entry_problems(entry: Any) -> List[str]:
    """Why an entry is malformed; [] when it is well formed."""
    if not isinstance(entry, dict):
        return ["an entry must be an object"]
    problems = []
    unknown = set(entry) - {"commit", "pr", "tart", "reason", "expires"}
    if unknown:
        problems.append(f"unknown keys {sorted(unknown)}")
    commit, pr, tart = entry.get("commit"), entry.get("pr"), entry.get("tart")
    if commit is not None and not (isinstance(commit, str) and _FULL_SHA.fullmatch(commit)):
        problems.append("commit must be a full 40-hex sha")
    if pr is not None and (isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0):
        problems.append("pr must be a positive integer")
    if tart is not None and not (isinstance(tart, str) and _VERSION.fullmatch(tart)):
        problems.append("tart must be a version like 2.43.0")
    if tart is not None and (commit is not None or pr is not None):
        problems.append("a tart entry names no commit or pr")
    if commit is None and pr is None and tart is None:
        problems.append("an entry names a commit, a pr or a tart version")
    if not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
        problems.append("reason must be a non-empty string")
    if _epoch(entry.get("expires")) is None:
        problems.append("expires must be a UTC time like 2026-12-18T00:00:00Z")
    return problems


def manifest_problems(value: Any) -> List[str]:
    """Why a parsed manifest is malformed; [] when it is well formed."""
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        return [f"the manifest's schema must be {SCHEMA}"]
    entries = value.get("entries")
    if not isinstance(entries, list):
        return ["entries must be a list"]
    return [f"entry {index}: {problem}" for index, entry in enumerate(entries)
            for problem in entry_problems(entry)]


def load(root: Path) -> Tuple[List[dict], List[str]]:
    """(well-formed entries, notes) from the manifest under `root`. No file is
    no entries; an unreadable file is no entries with a note (ordinary)."""
    path = Path(root) / MANIFEST
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError) as exc:
        return [], [f"{MANIFEST} unreadable, so nothing is urgent: {type(exc).__name__}"]
    if not isinstance(value, dict) or value.get("schema") != SCHEMA \
            or not isinstance(value.get("entries"), list):
        return [], [f"{MANIFEST} is not a {SCHEMA} manifest, so nothing is urgent"]
    entries, notes = [], []
    for index, entry in enumerate(value["entries"]):
        problems = entry_problems(entry)
        if problems:
            notes.append(f"entry {index} ignored: {'; '.join(problems)}")
        else:
            entries.append(entry)
    return entries, notes


def describe(entry: dict) -> str:
    if entry.get("tart"):
        return f"Tart {entry['tart']}"
    parts = []
    if entry.get("pr"):
        parts.append(f"#{entry['pr']}")
    if entry.get("commit"):
        parts.append(str(entry["commit"])[:12])
    return " ".join(parts)


def _subject_pr(subject: str) -> Optional[int]:
    found = _MERGE_SUBJECT.match(subject)
    return int(found.group(1)) if found else None


def match(entries: Iterable[dict], commits: List[Tuple[str, str]], now: float, *,
          tart_version: Optional[str] = None,
          deployed: Callable[[str], Optional[bool]] = lambda sha: True,
          ) -> Tuple[List[dict], List[str]]:
    """(matched entries, notes) for an update installing `commits` (first
    parent, as (sha, subject)) and, when `tart_version` is set, moving Tart to
    that version.

    `deployed(sha)` says whether a listed commit outside the range is already
    installed (True, ignored quietly), unknown (False) or a known commit this
    update does not install (None). A matched entry is returned with `commit` resolved.
    """
    by_sha = {sha: subject for sha, subject in commits}
    by_pr = {}
    for sha, subject in commits:
        pr = _subject_pr(subject)
        if pr is not None:
            by_pr.setdefault(pr, sha)
    matched: List[dict] = []
    notes: List[str] = []
    for entry in entries:
        name = describe(entry)
        expires = _epoch(entry["expires"]) or 0.0
        if expires <= now:
            notes.append(f"{name} ignored: expired at {entry['expires']}")
            continue
        if expires - now > MAX_LIFETIME_SECONDS:
            notes.append(f"{name} ignored: expires {entry['expires']}, more than "
                         f"{MAX_LIFETIME_SECONDS // 86400} days away")
            continue
        if entry.get("tart"):
            if tart_version is not None and entry["tart"] == tart_version:
                matched.append(dict(entry))
            continue
        commit = entry.get("commit")
        pr = entry.get("pr")
        if commit:
            if commit not in by_sha:
                state = deployed(commit)
                if state is False:
                    notes.append(f"{name} ignored: unknown commit")
                elif state is None:
                    notes.append(f"{name} not in this update (still soaking, red, or not "
                                 "on main)")
                continue
            if pr is not None and _subject_pr(by_sha[commit]) not in (None, pr):
                notes.append(f"{name} ignored: {commit[:12]} merges "
                             f"#{_subject_pr(by_sha[commit])}, not #{pr}")
                continue
            matched.append(dict(entry))
        elif pr in by_pr:
            matched.append({**entry, "commit": by_pr[pr]})
        else:
            notes.append(f"{name} not in this update (already installed, or not on the target)")
    return matched, notes


Fields = Dict[str, Any]


def event_fields(matched: List[dict], target: str) -> Fields:
    """The urgent_deploy event's fields: each entry with its reason."""
    return {"target": target[:12], "entries": [
        {key: entry[key] for key in ("commit", "pr", "tart", "reason", "expires") if key in entry}
        for entry in matched]}
